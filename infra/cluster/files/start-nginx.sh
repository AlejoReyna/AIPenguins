#!/bin/sh
set -eu

config_dir=$(mktemp -d /tmp/cp-nginx.XXXXXX)
asset_dir=/srv/media/play/v2/client
original_server=/etc/nginx/conf.d/default.conf

stock_nginx() {
    printf '%s\n' 'Using the original Nginx configuration because the optimization could not be applied.' >&2
    exec /docker-entrypoint.sh nginx -g 'daemon off;'
}
test_fail() {
    if [ "${1:-}" = test ]; then exit 1; fi
    stock_nginx
}

# Use the same content hashes in the page and the cache rules (club_penguin.swf
# included so the boot file itself can be hash-versioned like the other four).
for name in engine login shell create club_penguin; do
    digest=$(sha256sum "$asset_dir/$name.swf") || stock_nginx
    printf '%s %s\n' "$name" "${digest%% *}"
done >"$config_dir/hashes"

# Version stamps the 2017 client appends to its asset URLs. A preload is only
# useful when it matches the URL the SWF loader will request, so these are read
# from the page itself; if they cannot be found, static preloads are skipped.
client_version=$(sed -n 's/.*club_penguin\.swf?clientVersion=\([0-9][0-9]*\).*/\1/p' /srv/play/index.html | head -n 1)
config_version=$(sed -n "s/.*configVersion: *'\([0-9][0-9]*\)'.*/\1/p" /srv/play/index.html | head -n 1)

if awk -v cv="$client_version" -v cfg="$config_version" '
    NR==FNR {
            build = build (FNR==1 ? "" : ",") "\"" $1 ".swf\":\"" $2 "\""
            hash[$1] = $2
            next
        }
        /^<head>$/ {
            print
            print "<link rel=\"preconnect\" href=\"https://cdn.jsdelivr.net\" crossorigin>"
            # Warm the boot chain in parallel with the Ruffle wasm download/compile
            # instead of waiting for the SWF loaders to ask for each file in series.
            print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client/club_penguin.swf?v=" hash["club_penguin"] "\">"
            print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client/shell.swf?v=" hash["shell"] "\">"
            print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client/login.swf?v=" hash["login"] "\">"
            print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client/engine.swf?v=" hash["engine"] "\">"
            if (cv != "") {
                print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client//fonts/es/FontLibrary.swf?clientVersion=" cv "\">"
                print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client/notifications.swf?clientVersion=" cv "\">"
                print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client/banning.swf?clientVersion=" cv "\">"
                print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client/world.swf?clientVersion=" cv "\">"
                print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/v2/client/dependencies.json?clientVersion=" cv "\">"
            }
            if (cfg != "") {
                print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/web_service/environment_data.xml?configVersion=" cfg "\">"
                print "<link rel=\"preload\" as=\"fetch\" href=\"/media/play/es/web_service/game_configs.bin?configVersion=" cfg "\">"
            }
            next
        }
        /fonts\.googleapis\.com/ {
            # The webfont CSS blocks every later script (incl. Ruffle). Load it
            # without blocking; font-display=swap already limits the FOUT window.
            if (sub(/rel="stylesheet"/, "rel=\"preload\" as=\"style\" onload=\"this.rel='"'"'stylesheet'"'"'\"")) fonts++
            print
            next
        }
        /^      const build = await fetch/ && index($0, "/puffle/build.json") {
            print "      const build = {" build "};"
            replacing = 1
            count++
            next
        }
        replacing && /^      \}\);$/ { replacing = 0; next }
        /club_penguin\.swf\?clientVersion=/ {
            if (sub(/club_penguin\.swf\?clientVersion=[0-9]+/, "club_penguin.swf?v=" hash["club_penguin"])) club++
            print
            next
        }
        !replacing { print }
        END { if (count != 1 || replacing || club != 1 || fonts != 1) exit 1 }
    ' "$config_dir/hashes" /srv/play/index.html >"$config_dir/index.html"; then
    index_file="$config_dir/index.html"
else
    index_file=/srv/play/index.html
fi

# Patched service worker, served in place of the stock one:
# - the five hash-versioned boot SWFs no longer bypass every cache with a
#   no-store network fetch on each visit (their ?v=<sha256> URLs are content
#   addressed, so a cache-first hit can never serve a stale patch);
# - the media stale-while-revalidate pass only hits the network when the cached
#   copy is older than one hour, instead of re-downloading every media file in
#   the background on every visit and competing with the boot chain for the
#   home uplink.
if awk '
        /endsWith\(.\/engine\.swf.\)/ { bypass = 1; bc++; next }
        bypass && /^  }$/ { bypass = 0; next }
        bypass { next }
        /const refresco = fetch\(event\.request\)\.then/ {
            sub(/fetch\(event\.request\)/, "((cached \\&\\& (Date.now() - new Date(cached.headers.get(\"date\") || 0).getTime() < 3600000)) ? Promise.resolve(cached) : fetch(event.request))")
            rc++
            print
            next
        }
        { print }
        END { if (bc != 1 || rc != 1 || bypass) exit 1 }
    ' /srv/play/sw.js >"$config_dir/sw.js" && grep -q 'Promise.resolve(cached)' "$config_dir/sw.js"; then
    sw_file="$config_dir/sw.js"
else
    sw_file=/srv/play/sw.js
fi

# Grant freshness only to URLs matching the bytes in this container. Generic
# media gets one day (the client versions those URLs by query param, and the
# service worker already revalidates hourly); content-hashed Ruffle files get
# a year because their names change with their content.
{
    printf '%s\n' 'map_hash_bucket_size 128;' 'map "$uri?$args" $game_asset_cache {' '    default "no-store";'
    while read -r name digest; do
        printf '    "/media/play/v2/client/%s.swf?v=%s" "public, max-age=31536000, immutable";\n' "$name" "$digest"
    done <"$config_dir/hashes"
    printf '%s\n' '}'
    printf '%s\n' 'map "$uri" $media_cache {' '    default "public, max-age=86400";' '    ~^/ruffle/(core\.ruffle\.[a-f0-9]+\.js|[a-f0-9]+\.wasm)$ "public, max-age=31536000, immutable";' '}'
} >"$config_dir/cache.conf"

static_suffix='; add_header Cache-Control $media_cache; access_log off; gzip on; gzip_vary on; gzip_proxied any; gzip_comp_level 6; gzip_min_length 1024; gzip_types text/plain text/css application/javascript application/json application/xml text/xml application/wasm; }'

if ! awk -v index_file="$index_file" -v sw_file="$sw_file" -v static_suffix="$static_suffix" '
        /^    location = \/media\/play\/v2\/client\/(engine|login|shell|create)\.swf \{/ { versioned_asset = 1 }
        versioned_asset && /add_header Cache-Control/ {
            sub(/add_header Cache-Control .+;/, "add_header Cache-Control $game_asset_cache;")
            changed++
        }
        /^    }/ { versioned_asset = 0 }
        /^    location = \/media\/play\/v2\/client\/club_penguin\.swf \{/ { club_seen = 1 }
        /^    location = \/sw\.js \{/ {
            sub(/add_header Cache-Control .+;/, "add_header Cache-Control '\''no-store'\''; alias " sw_file ";")
            swc++
        }
        /^    location \/media\/ \{/ {
            if (!club_seen) {
                print "    location = /media/play/v2/client/club_penguin.swf {"
                print "        alias /srv/media/play/v2/client/club_penguin.swf;"
                print "        add_header Cache-Control $game_asset_cache;"
                print "    }"
                clubin++
            }
            if (sub(/; \}/, static_suffix)) static++
            print
            next
        }
        /^    location \/(ruffle|play\/v2|v2)\/ \{/ {
            if (sub(/; \}/, static_suffix)) static++
            print
            next
        }
        /location ~ .*index\|register\|reglas/ {
            sub(/; \}/, "; gzip on; gzip_vary on; gzip_proxied any; gzip_comp_level 3; }")
            print "    location = /index.html {"
            print "        alias " index_file ";"
            print "        add_header Cache-Control no-store;"
            print "        gzip on; gzip_vary on; gzip_proxied any; gzip_comp_level 3;"
            print "    }"
            html++
        }
        { print }
        END { if (changed != 4 || html != 1 || clubin != 1 || static != 4 || swc != 1) exit 1 }
    ' "$original_server" >"$config_dir/default.conf"; then
    test_fail "${1:-}"
fi

sed "s|include /etc/nginx/conf.d/\*.conf;|include $config_dir/cache.conf; include $config_dir/default.conf;|" \
    /etc/nginx/nginx.conf | sed 's|sendfile        on;|sendfile on;\n    tcp_nopush    on;\n    output_buffers 64 256k;|' >"$config_dir/nginx.conf"

if [ "${1:-}" = test ]; then
    if [ "$index_file" = /srv/play/index.html ]; then exit 1; fi
    grep -F 'const build = {' "$index_file" >/dev/null || exit 1
    grep -F 'as="fetch"' "$index_file" >/dev/null || exit 1
    grep -F 'club_penguin.swf?v=' "$index_file" >/dev/null || exit 1
    grep -F 'media_cache' "$config_dir/default.conf" >/dev/null || exit 1
    if [ "$sw_file" != /srv/play/sw.js ]; then grep -F 'Promise.resolve(cached)' "$sw_file" >/dev/null || exit 1; fi
    exec nginx -t -c "$config_dir/nginx.conf"
fi
nginx -t -c "$config_dir/nginx.conf" || stock_nginx
exec /docker-entrypoint.sh nginx -c "$config_dir/nginx.conf" -g 'daemon off;'
