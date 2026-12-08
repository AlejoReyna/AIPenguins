#!/bin/sh
set -eu

config_dir=$(mktemp -d /tmp/cp-nginx.XXXXXX)
asset_dir=/srv/media/play/v2/client
original_server=/etc/nginx/conf.d/default.conf

stock_nginx() {
    printf '%s\n' 'Using the original Nginx configuration because the optimization could not be applied.' >&2
    exec /docker-entrypoint.sh nginx -g 'daemon off;'
}

# Use the same content hashes in the page and the cache rules.
for name in engine login shell create; do
    digest=$(sha256sum "$asset_dir/$name.swf") || stock_nginx
    printf '%s %s\n' "$name" "${digest%% *}"
done >"$config_dir/hashes"

if awk '
    NR==FNR {
        build = build (FNR==1 ? "" : ",") "\"" $1 ".swf\":\"" $2 "\""
        next
    }
    /^<head>$/ {
        print
        print "<link rel=\"preconnect\" href=\"https://cdn.jsdelivr.net\" crossorigin>"
        next
    }
    /^      const build = await fetch/ && index($0, "/puffle/build.json") {
        print "      const build = {" build "};"
        replacing = 1
        count++
        next
    }
    replacing && /^      \}\);$/ { replacing = 0; next }
    !replacing { print }
    END { if (count != 1 || replacing) exit 1 }
' "$config_dir/hashes" /srv/play/index.html >"$config_dir/index.html"; then
    index_file="$config_dir/index.html"
else
    index_file=/srv/play/index.html
fi

# Grant freshness only to URLs matching the bytes in this container.
{
    printf '%s\n' 'map_hash_bucket_size 128;' 'map "$uri?$args" $game_asset_cache {' '    default "no-store";'
    while read -r name digest; do
        printf '    "/media/play/v2/client/%s.swf?v=%s" "public, max-age=86400, immutable";\n' "$name" "$digest"
    done <"$config_dir/hashes"
    printf '%s\n' '}'
} >"$config_dir/cache.conf"

if ! awk -v index_file="$index_file" '
    /^    location = \/media\/play\/v2\/client\/(engine|login|shell|create)\.swf \{/ { versioned_asset = 1 }
    versioned_asset && /add_header Cache-Control/ {
        sub(/add_header Cache-Control .+;/, "add_header Cache-Control $game_asset_cache;")
        changed++
    }
    /^    }/ { versioned_asset = 0 }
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
    END { if (changed != 4 || html != 1) exit 1 }
' "$original_server" >"$config_dir/default.conf"; then
    if [ "${1:-}" = test ]; then exit 1; fi
    stock_nginx
fi

sed "s|include /etc/nginx/conf.d/\*.conf;|include $config_dir/cache.conf; include $config_dir/default.conf;|" \
    /etc/nginx/nginx.conf >"$config_dir/nginx.conf"
if [ "${1:-}" = test ]; then
    if [ "$index_file" = /srv/play/index.html ]; then exit 1; fi
    grep -F 'const build = {' "$index_file"
    exec nginx -t -c "$config_dir/nginx.conf"
fi
nginx -t -c "$config_dir/nginx.conf" || stock_nginx
exec /docker-entrypoint.sh nginx -c "$config_dir/nginx.conf" -g 'daemon off;'
