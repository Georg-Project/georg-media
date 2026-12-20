#!/bin/sh
# Re-key Georg's WordPress publications to the church-UUID key form.
# Run on the church web server; idempotent.
set -eu
WP="sudo -u www-data php /usr/local/lib/wp-cli/wp-cli.phar --path=/var/www/html"

# publication 1 (website)
IDS="$($WP post list --post_type=ctc_sermon --post_status=any --meta_key=_georg_publication_key --meta_value='georg:stpaul:sermon-1:website' --field=ID)"
IDS="$IDS $($WP post list --post_type=attachment --post_status=inherit,private --meta_key=_georg_publication_key --meta_value='georg:stpaul:sermon-1:website' --field=ID)"
for ID in $IDS; do
  $WP post meta update "$ID" _georg_publication_key 'georg:9a632284-4f17-4c03-aa3a-5dc2706d4279:sermon-1:website'
done
