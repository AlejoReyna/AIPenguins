#!/usr/bin/env python3
"""Compute, verify, publish and record lab releases.

A release is a set of per-component image tags. Tags are derived from the content
of each component's inputs (its tracked files, the pinned upstream revisions it
uses and an optional salt), so:

* a change that only touches the frontend produces a new `web` tag and leaves
  `database` (PostgreSQL) on its existing tag, hence no restart;
* an image that already exists in the registry for that fingerprint is reused,
  never rebuilt (the web image carries ~1.7 GiB of media);
* every tag maps back to a commit through the release manifest, and `latest` is
  never used.

Subcommands: resolve, publish, manifest, tfvars, list, fetch. See --help.
"""
import argparse
import base64
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lablib  # noqa: E402
from lablib import ROOT, TAG_RE, fail, git, run  # noqa: E402

FINGERPRINT_VERSION = 'clubpenguin-release-v1'

# Local images are clubpenguin/<name>. `contexts` are the named build
# contexts consumed by the Dockerfile; `sources` are the pinned upstream inputs.
COMPONENTS = {
    'runtime': {'prefix': 'rt', 'sources': ['houdini', 'dash'],
                'contexts': {'houdini': 'vendor/houdini', 'dash': 'vendor/dash',
                             'puffle': 'experiments/puffle_sim', 'production': 'production/puffle',
                             'lab': 'production/lab'}},
    'database': {'prefix': 'db', 'sources': ['houdini'], 'contexts': {'houdini': 'vendor/houdini'}},
    'web': {'prefix': 'web', 'sources': ['vanilla-media', 'ruffle'],
            'contexts': {'media': 'vendor/vanilla-media', 'ruffle': 'vendor/ruffle'}},
    # Appears only when containers/bots/Dockerfile is tracked in Git.
    'bots': {'prefix': 'bots', 'sources': [], 'contexts': {}, 'optional': True},
    # RAG embedding sidecar for the bots pod (infra/cluster/rag.tf); built from a
    # subfolder of the bots tree. Appears only when its Dockerfile is tracked.
    'embedder': {'prefix': 'emb', 'sources': [], 'contexts': {}, 'optional': True,
                 'dir': 'containers/bots/embedder'},
}


def component_dir(component):
    return COMPONENTS[component].get('dir', f'containers/{component}')


def enabled_components(root=ROOT):
    names = []
    for name, spec in COMPONENTS.items():
        if spec.get('optional') and not tracked_files(name, root).get('%s/Dockerfile' % component_dir(name)):
            continue
        names.append(name)
    return names


def tracked_files(component, root=ROOT):
    """Return {relative path: absolute path} for the tracked files of a component."""
    extra = {'runtime': ['experiments/puffle_sim', 'production/puffle', 'production/lab'],
             'web': ['experiments/puffle_sim', 'production/puffle', 'scripts/build-puffle-client.py']}
    out = run(['git', '-C', str(root), 'ls-files', '-z', '--', component_dir(component),
               *extra.get(component, [])],
              quiet=True).stdout
    return {p: Path(root) / p for p in out.split('\0') if p}


def source_revisions(root=ROOT):
    sources = json.loads((Path(root) / 'sources.json').read_text())
    revisions = {name: spec['revision'] for name, spec in sources.items()}
    # Ruffle is pinned by checksum inside fetch-sources.py rather than sources.json.
    fetch = (Path(root) / 'scripts/fetch-sources.py').read_text()
    match = re.search(r"^RUFFLE_SHA256\s*=\s*'([0-9a-f]{64})'", fetch, re.MULTILINE)
    if not match:
        fail('Could not read the pinned Ruffle checksum from scripts/fetch-sources.py')
    revisions['ruffle'] = match.group(1)
    return revisions


def fingerprint(component, root=ROOT, revisions=None, salt=''):
    spec = COMPONENTS[component]
    revisions = revisions or source_revisions(root)
    digest = hashlib.sha256()
    digest.update(f'{FINGERPRINT_VERSION}\0{component}\0{salt}\n'.encode())
    files = tracked_files(component, root)
    if not files:
        fail(f'No tracked files for component {component}')
    for relative in sorted(files):
        content = files[relative].read_bytes()
        digest.update(f'{relative}\0{hashlib.sha256(content).hexdigest()}\n'.encode())
    for name in spec['sources']:
        digest.update(f'source:{name}:{revisions[name]}\n'.encode())
    return digest.hexdigest()


def dirty_paths(root=ROOT):
    status = run(['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=no',
                  '--', 'containers', 'experiments', 'production', 'sources.json',
                  'scripts/fetch-sources.py', 'scripts/build-puffle-client.py'], quiet=True).stdout
    return [line for line in status.splitlines() if line.strip()]


def tag_for(component, root=ROOT, salt='', revisions=None):
    return '%s-%s' % (COMPONENTS[component]['prefix'], fingerprint(component, root, revisions, salt)[:12])


def parse_pins(values):
    pins = {}
    for item in values or []:
        name, _, tag = item.partition('=')
        if name not in COMPONENTS or not TAG_RE.fullmatch(tag) or tag == 'latest':
            fail(f'Invalid --pin "{item}": expected component=tag (never latest)')
        pins[name] = tag
    return pins


# --- registry access -----------------------------------------------------------

def registry_tag(config_dir, prefix, component, tag):
    """Return a GHCR manifest digest, or None only when the image does not exist."""
    reference = f'{prefix}/{component}:{tag}'
    result = run(['crane', 'digest', reference], env={'DOCKER_CONFIG': str(config_dir)},
                 check=False, quiet=True, timeout=120)
    digest = result.stdout.strip()
    if result.returncode == 0 and re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        return digest
    message = result.stderr.strip()
    if result.returncode and ('manifest unknown' in message.lower() or message.endswith(f'{reference}: not found')):
        return None
    fail('Could not query ' + reference + ': ' + lablib.redact(message[-400:]))


def resolve(args):
    root = ROOT
    cfg = lablib.load_config('registry') if not args.offline else {}
    revisions = source_revisions(root)
    dirty = dirty_paths(root)
    if dirty and not args.allow_dirty:
        fail('Tracked release inputs have uncommitted changes; commit them or pass --allow-dirty '
             '(never for a published release):\n' + '\n'.join(dirty))
    pins = parse_pins([x for x in cfg.get('CP_RELEASE_PINS', '').split(',') if x])
    pins.update(parse_pins(args.pin))
    release = {'schema': 1, 'commit': git('rev-parse', 'HEAD'), 'dirty': bool(dirty), 'components': {}}
    with (nullcontext() if args.offline else registry_config()) as config_dir:
        for name in enabled_components(root):
            entry = {'fingerprint': fingerprint(name, root, revisions, args.salt)}
            if name in pins:
                entry.update(tag=pins[name], source='pinned')
            else:
                entry.update(tag='%s-%s' % (COMPONENTS[name]['prefix'], entry['fingerprint'][:12]), source='computed')
            if args.offline:
                entry['registry_digest'] = None
            else:
                entry['registry_digest'] = registry_tag(config_dir, cfg['CP_REGISTRY'], name, entry['tag'])
            entry['needs_build'] = entry['registry_digest'] is None
            if entry['needs_build'] and entry['source'] == 'pinned' and not args.offline:
                fail(f'Pinned tag clubpenguin/{name}:{entry["tag"]} does not exist in the registry')
            release['components'][name] = entry
    write_output(release, args.out)
    for name, entry in release['components'].items():
        print('%-9s %-22s %-8s %s' % (name, entry['tag'], entry['source'],
                                       'build' if entry['needs_build'] else 'reuse ' + str(entry['registry_digest'])[:19]))


def write_output(data, out):
    if out:
        lablib.write_json(out, data)
    else:
        print(json.dumps(data, indent=2, sort_keys=True))


# --- build and test ----------------------------------------------------------------

def sources_to_fetch(to_build, stub_web=False):
    """Pinned sources to download before building: those of the pending components, plus the ones the tests need.

    The isolated tests and the bot/puffle suites always run against the runtime image and read
    vendor/houdini and vendor/dash, even when only the web image is pending. A clean CI workspace has
    neither, so fetching only the pending components' sources made a web-only release fail its tests.
    When a reused computed web image is absent locally, stub-media testing still needs Ruffle.
    """
    needed = set(to_build) | {'runtime', 'database'}
    sources = {s for n in needed for s in COMPONENTS[n]['sources']}
    if stub_web:
        sources.add('ruffle')
    return sorted(sources)


def build(args):
    """Build what the release needs for linux/arm64 and test it in isolation.

    Build and publish only missing artifacts. Run the isolated tests against the exact
    registry artifacts for reused tags, including pinned PostgreSQL images.
    """
    release = json.loads(Path(args.release).read_text())
    comps = release['components']
    pending = [n for n, e in comps.items() if e['needs_build']]
    if not pending:
        print('Every component already exists in the registry for these inputs: nothing to build or test.')
        return
    to_build = sorted(pending)
    reused = [name for name in comps if name not in pending]
    to_pull = []
    stub_web_tag = None
    for name in reused:
        entry = comps[name]
        local_ref = f'clubpenguin/{name}:{entry["tag"]}'
        if local_image_matches(local_ref, entry.get('registry_digest'), args.platform):
            print(f'Using local reused {name} image ({entry["tag"]})', flush=True)
            continue
        # Reused computed web images carry ~4 GiB of static media that is slow to pull
        # and not read by test-containers.py; verify nginx/proxy routes with an ephemeral
        # stub-media image built from the exact checked-out web files instead.
        if name == 'web' and entry.get('source') != 'pinned':
            stub_web_tag = f'{entry["tag"]}-test-stub'
            print(
                f'Reused web image {entry["tag"]} is not cached locally; '
                f'testing nginx routes with ephemeral stub-media image {stub_web_tag}',
                flush=True,
            )
            continue
        to_pull.append(name)
    # Reuse the exact registry artifacts, especially a pinned PostgreSQL image.
    # Rebuilding a pinned tag locally could test different base layers than the
    # image actually deployed, even when its Dockerfile has not changed.
    if to_pull:
        cfg = lablib.load_config('registry')
        with registry_config() as directory:
            for name in to_pull:
                origin = f'{cfg["CP_REGISTRY"]}/{name}@{comps[name]["registry_digest"]}'
                print(f'Pulling reused {name} image', flush=True)
                run_visible(['docker', '--config', directory, 'pull', '--platform', args.platform, origin], 1800)
                run(['docker', '--config', directory, 'tag', origin, f'clubpenguin/{name}:{comps[name]["tag"]}'], quiet=True)
    sources = sources_to_fetch(to_build, stub_web=bool(stub_web_tag))
    py = sys.executable
    run([py, str(ROOT / 'scripts/fetch-sources.py'), '--only', ','.join(sources)], timeout=3600)
    command = [py, str(ROOT / 'scripts/build-images.py'), '--platform', args.platform, '--components', ','.join(to_build)]
    for name in to_build:
        command += ['--component-tag', f'{name}={comps[name]["tag"]}']
    run_visible(command, 7200)
    require_arm64([f'clubpenguin/{n}:{comps[n]["tag"]}' for n in pending])
    stub_web_image = f'clubpenguin/web:{stub_web_tag}' if stub_web_tag else None
    try:
        if stub_web_image:
            run_visible([py, str(ROOT / 'scripts/build-images.py'), '--platform', args.platform,
                         '--components', 'web', '--web-media', 'stub',
                         '--component-tag', f'web={stub_web_tag}'], 1800)
            platform = local_platform(stub_web_image)
            if platform != args.platform:
                fail(f'{stub_web_image} is {platform}; expected {args.platform}')
        test = [py, str(ROOT / 'scripts/test-containers.py'), '--tag', comps['runtime']['tag'],
                '--component-tag', f'database={comps["database"]["tag"]}', '--puffle']
        if comps['database']['source'] == 'pinned':
            test.append('--apply-welcome-puffle-migration')
        if 'web' in comps:
            test += ['--web-tag', stub_web_tag or comps['web']['tag']]
        if 'bots' in comps:
            test += ['--bots-tag', comps['bots']['tag']]
            run(['bash', str(ROOT / 'scripts/run-bot-tests.sh'),
                 f'clubpenguin/bots:{comps["bots"]["tag"]}'], timeout=1800)
        result = run(test, timeout=1800)
        print(result.stdout.strip())
        run(['bash', str(ROOT / 'scripts/run-puffle-tests.sh'),
             f'clubpenguin/runtime:{comps["runtime"]["tag"]}'], timeout=1800)
    finally:
        if stub_web_image:
            run(['docker', 'rmi', stub_web_image], check=False, quiet=True)


# --- local image checks and publication ------------------------------------------

def local_platform(image):
    result = run(['docker', 'image', 'inspect', '--format', '{{.Os}}/{{.Architecture}}', image], quiet=True)
    return result.stdout.strip()


def local_image_matches(image, digest, platform='linux/arm64'):
    """Return True if ``image`` is cached locally for ``platform`` with ``digest`` and full media."""
    if not digest:
        return False
    result = run(['docker', 'image', 'inspect', '--format', '{{json .}}', image], check=False, quiet=True)
    if result.returncode != 0 or not result.stdout.strip():
        return False
    try:
        info = json.loads(result.stdout)
    except ValueError:
        return False
    if not isinstance(info, dict):
        return False
    if f'{info.get("Os")}/{info.get("Architecture")}' != platform:
        return False
    if ((info.get('Config') or {}).get('Labels') or {}).get('clubpenguin.test-only'):
        return False
    return info.get('Id') == digest or any(
        entry.endswith(f'@{digest}') for entry in (info.get('RepoDigests') or [])
    )


def require_arm64(images):
    for image in images:
        platform = local_platform(image)
        if platform != 'linux/arm64':
            fail(f'{image} is {platform}; deployment images must be linux/arm64')
        marker = run(['docker', 'image', 'inspect', '--format',
                      '{{index .Config.Labels "clubpenguin.test-only"}}', image], quiet=True).stdout.strip()
        if marker:
            fail(f'{image} was built for tests only ({marker}); build it with full media before publishing')
        print(f'ok  {image} is linux/arm64')


def docker_origin_config():
    return Path(os.environ.get('DOCKER_CONFIG') or (Path.home() / '.docker'))


def isolated_docker_config(directory, username, token):
    """Create a throwaway Docker config holding the push credential.

    The operator's own ~/.docker (and any registry login in it) is neither read for
    credentials nor modified: only its contexts and CLI plugins are linked in so the
    same Docker engine keeps working.
    """
    origin = docker_origin_config()
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = ''
    original_config = origin / 'config.json'
    if original_config.is_file():
        try:
            current = json.loads(original_config.read_text()).get('currentContext', '')
        except (OSError, ValueError):
            current = ''
    plugin_dirs = [str(origin / 'cli-plugins'), '/opt/homebrew/lib/docker/cli-plugins',
                   '/usr/local/lib/docker/cli-plugins', '/usr/libexec/docker/cli-plugins',
                   '/usr/lib/docker/cli-plugins']
    auth = base64.b64encode(f'{username}:{token}'.encode()).decode()
    config = {'auths': {'ghcr.io': {'auth': auth}}, 'cliPluginsExtraDirs': plugin_dirs}
    if current:
        config['currentContext'] = current
    lablib.write_private(directory / 'config.json', json.dumps(config))
    for name in ('contexts', 'buildx'):
        if (origin / name).exists() and not (directory / name).exists():
            (directory / name).symlink_to(origin / name)
    return directory


@contextmanager
def registry_config():
    username = os.environ.get('CP_REGISTRY_PUSH_USER') or os.environ.get('GITHUB_ACTOR')
    token = os.environ.get('CP_REGISTRY_PUSH_TOKEN')
    if not username or not token:
        fail('Set CP_REGISTRY_PUSH_USER and CP_REGISTRY_PUSH_TOKEN for GHCR access.')
    with tempfile.TemporaryDirectory(prefix='cp-ghcr-') as directory:
        isolated_docker_config(directory, username, token)
        yield directory


def run_visible(command, timeout, env=None):
    """Show non-secret image operation output without buffering its pipes."""
    try:
        subprocess.run(command, check=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        fail(f'Timed out after {timeout}s: {command[0]}')
    except subprocess.CalledProcessError as exc:
        fail(f'{command[0]} failed with exit code {exc.returncode}')


def publish(args):
    cfg = lablib.load_config('registry')
    release = json.loads(Path(args.release).read_text())
    todo = [(n, e) for n, e in release['components'].items() if e['needs_build']]
    if not todo:
        print('Nothing to publish: every component already exists in the registry.')
        write_output(release, args.out or args.release)
        return
    for name, entry in todo:
        if not TAG_RE.fullmatch(entry['tag']) or entry['tag'] == 'latest':
            fail(f'Refusing to publish {name} with tag {entry["tag"]}')
    local = [f'clubpenguin/{n}:{e["tag"]}' for n, e in todo]
    require_arm64(local)
    with registry_config() as config_dir:
        for name, entry in todo:
            source = f'clubpenguin/{name}:{entry["tag"]}'
            target = f'{cfg["CP_REGISTRY"]}/{name}:{entry["tag"]}'
            # Export one image at a time. Crane streams layers from the Mac
            # and retries registry requests without Docker Desktop's push timeout.
            with tempfile.TemporaryDirectory(prefix='cp-image-') as directory:
                archive = Path(directory) / 'image.tar'
                print(f'Pushing {source}', flush=True)
                run_visible(['docker', 'image', 'save', '--output', str(archive), source], 1800)
                run_visible(['crane', 'push', str(archive), target], 7200,
                            env={**os.environ, 'DOCKER_CONFIG': config_dir})
            digest = registry_tag(config_dir, cfg['CP_REGISTRY'], name, entry['tag'])
            if not digest:
                fail(f'{target} is not visible in the registry after pushing')
            entry.update(registry_digest=digest, needs_build=False, published=True, platform='linux/arm64')
            print(f'published {source} {digest}')
    write_output(release, args.out or args.release)


# --- manifest, terraform variables, local history ---------------------------------

def build_manifest(release, run_info):
    components = {}
    for name, entry in release['components'].items():
        components[name] = {
            'tag': entry['tag'], 'fingerprint': entry['fingerprint'], 'source': entry['source'],
            'digest': entry.get('registry_digest'), 'platform': entry.get('platform', 'linux/arm64'),
            'published_by_this_run': bool(entry.get('published')),
        }
    return {'schema': 1, 'features': {'puffle': True}, 'commit': release['commit'], 'created_utc': time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()),
            'run': run_info, 'components': components}


def manifest(args):
    release = json.loads(Path(args.release).read_text())
    for name, entry in release['components'].items():
        if not entry.get('registry_digest'):
            fail(f'{name} has no registry digest; publish the release first')
    run_info = {'build_id': os.environ.get('BUILD_BUILDID', 'local'),
                'build_number': os.environ.get('BUILD_BUILDNUMBER', 'local'),
                'branch': os.environ.get('BUILD_SOURCEBRANCH', git('rev-parse', '--abbrev-ref', 'HEAD'))}
    write_output(build_manifest(release, run_info), args.out)


def verify_public(args):
    cfg = lablib.load_config('registry')
    data = json.loads(Path(args.manifest).read_text())
    with tempfile.TemporaryDirectory(prefix='cp-ghcr-public-') as directory:
        # An empty Docker config has no credentials or credential helper.
        lablib.write_private(Path(directory) / 'config.json', '{"auths":{}}')
        for name, entry in data['components'].items():
            digest = registry_tag(directory, cfg['CP_REGISTRY'], name, entry['tag'])
            if not digest or digest != entry.get('digest'):
                fail(f'{name}:{entry["tag"]} does not resolve anonymously to the published digest.')
            print(f'{cfg["CP_REGISTRY"]}/{name}:{entry["tag"]} is public.')


def manifest_to_tfvars(data, public_hostname):
    """Terraform variables for a manifest (from a fresh release or a rollback target)."""
    comps = data['components']
    values = {'runtime_image_tag': comps['runtime']['tag'], 'database_image_tag': comps['database']['tag'],
              'web_image_tag': comps['web']['tag']}
    if 'bots' in comps:
        values['bots_image_tag'] = comps['bots']['tag']
    if 'embedder' in comps:
        values['bots_embedder_image_tag'] = comps['embedder']['tag']
    for tag in values.values():
        if not TAG_RE.fullmatch(tag) or tag == 'latest':
            fail('Manifest contains an invalid image tag')
    values['release_info'] = {
        'commit': data['commit'], 'runtime_tag': values['runtime_image_tag'],
        'database_tag': values['database_image_tag'], 'web_tag': values['web_image_tag'],
        'manifest_created_utc': data['created_utc'], 'pipeline_run': str(data.get('run', {}).get('build_id', '')),
    }
    return values


def tfvars(args):
    data = json.loads(Path(args.manifest).read_text())
    write_output(manifest_to_tfvars(data, None), args.out)


def record_manifest(data, cfg):
    name = 'releases/%s-%s.json' % (data['recorded_utc'], data['commit'][:12])
    path = manifest_file(cfg, name)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with open(path, 'x', opener=_private_manifest_opener) as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write('\n')
    return name


def _private_manifest_opener(path, flags):
    return os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0), 0o600)


def manifest_file(cfg, name):
    if not re.fullmatch(r'releases/\d{8}T\d{6}Z-[0-9a-f]{12}\.json', name):
        fail('Invalid release manifest name')
    return lablib.backup_root(cfg) / name


def list_manifests(cfg):
    root = lablib.backup_root(cfg)
    return sorted(str(path.relative_to(root)) for path in (root / 'releases').glob('*.json')
                  if re.fullmatch(r'\d{8}T\d{6}Z-[0-9a-f]{12}\.json', path.name))


def fetch_manifest(cfg, name, destination):
    data = json.loads(manifest_file(cfg, name).read_text())
    lablib.write_json(destination, data)
    return data


def list_cmd(args):
    cfg = lablib.load_config()
    for name in list_manifests(cfg):
        print(name)


def fetch_cmd(args):
    cfg = lablib.load_config()
    names = list_manifests(cfg)
    if args.name == 'previous':
        if len(names) < 2:
            fail('There is no previous release manifest in the registry of releases')
        name = names[-2]
    elif args.name == 'latest':
        if not names:
            fail('No release manifest has been recorded on this runner.')
        name = names[-1]
    else:
        name = args.name
    data = fetch_manifest(cfg, name, args.out)
    print(f'Fetched {name}: commit {data["commit"][:12]}, tags ' +
          ', '.join(f'{k}={v["tag"]}' for k, v in data['components'].items()))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('resolve', help='compute component tags and query the registry')
    p.add_argument('--out')
    p.add_argument('--salt', default='', help='change to force new tags (e.g. refreshed base images)')
    p.add_argument('--pin', action='append', metavar='COMPONENT=TAG',
                   help='keep an existing published tag (migration); repeatable')
    p.add_argument('--offline', action='store_true', help='skip registry queries (tests)')
    p.add_argument('--allow-dirty', action='store_true')
    p.set_defaults(func=resolve)
    p = sub.add_parser('publish', help='push locally built ARM64 images and record digests')
    p.add_argument('--release', required=True)
    p.add_argument('--out')
    p.set_defaults(func=publish)
    p = sub.add_parser('build', help='build the missing components for ARM64 and run the isolated tests')
    p.add_argument('--release', required=True)
    p.add_argument('--platform', default='linux/arm64')
    p.set_defaults(func=build)
    p = sub.add_parser('manifest', help='write the release manifest after publication')
    p.add_argument('--release', required=True)
    p.add_argument('--out')
    p.set_defaults(func=manifest)
    p = sub.add_parser('verify-public', help='verify published image digests without registry credentials')
    p.add_argument('--manifest', required=True)
    p.set_defaults(func=verify_public)
    p = sub.add_parser('tfvars', help='derive Terraform variables from a manifest')
    p.add_argument('--manifest', required=True)
    p.add_argument('--out')
    p.set_defaults(func=tfvars)
    sub.add_parser('list', help='list recorded release manifests').set_defaults(func=list_cmd)
    p = sub.add_parser('fetch', help='download a recorded manifest (name, "latest" or "previous")')
    p.add_argument('name')
    p.add_argument('--out', required=True)
    p.set_defaults(func=fetch_cmd)
    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
