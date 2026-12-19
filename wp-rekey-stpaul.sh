#!/bin/sh
# Re-key Georg's WordPress publications to the church-UUID key form.
# Run on the church web server; idempotent.
set -eu
WP="sudo -u www-data php /usr/local/lib/wp-cli/wp-cli.phar --path=/var/www/html"

# publication 1 (website)
IDS="$($WP post list --post_type=ctc_sermon --post_status=any --meta_key=_georg_publication_key --meta_value='georg:stpaul:sermon-1:website' --field=ID)"
IDS="$IDS $($WP post list --post_type=attachment --post_status=inherit,private --meta_key=_georg_publication_key --meta_value='georg:stpaul:sermon-1:website' --field=ID)"
for ID in $IDS; do
  $WP post meta update "$ID" _georg_publication_key 'georg:9056ced8-9269-4a54-b579-e09b5c0fd3bf:sermon-1:website'
done
