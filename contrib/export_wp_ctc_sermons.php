<?php
// SPDX-License-Identifier: AGPL-3.0-only
/**
 * Read-only WordPress ChurchThemes (ctc_sermon) exporter for Georg bulk import.
 *
 * Usage:
 *   php contrib/export_wp_ctc_sermons.php --wp-load=/path/wp-load.php --out=sermons.jsonl
 */

function exporter_stderr() {
    static $stream = null;
    if ($stream === null) {
        $stream = defined('STDERR') ? STDERR : fopen('php://stderr', 'wb');
    }
    return $stream;
}

function exporter_error(string $message): void {
    fwrite(exporter_stderr(), $message);
}

if (PHP_SAPI !== 'cli') {
    exporter_error("This exporter must run from the command line.\n");
    exit(1);
}

function exporter_usage(): void {
    exporter_error("Usage: php export_wp_ctc_sermons.php --wp-load=<path> [--out=<path.jsonl>] [--audio-base-url=<https://...>] [--audio-dir=<path>] [--skip-georg-published] [--exclude-podcast-excluded]\n");
}

function exporter_option_value(array $args, string $name): ?string {
    $prefix = '--' . $name . '=';
    foreach ($args as $arg) {
        if (str_starts_with($arg, $prefix)) {
            return substr($arg, strlen($prefix));
        }
    }
    return null;
}

function exporter_has_flag(array $args, string $name): bool {
    return in_array('--' . $name, $args, true);
}

function exporter_decode_entities(string $text): string {
    for ($i = 0; $i < 3; $i++) {
        $decoded = html_entity_decode($text, ENT_QUOTES | ENT_HTML5, 'UTF-8');
        if ($decoded === $text) {
            break;
        }
        $text = $decoded;
    }
    return $text;
}

function exporter_strip_carriage_artifacts(string $text): string {
    $text = preg_replace('/&#(?:13|x0?d);/i', "\r", $text) ?? $text;
    $text = str_replace("\r\n", "\n", $text);
    return str_replace("\r", "\n", $text);
}

function exporter_clean_metadata_text(string $text): string {
    $text = exporter_strip_carriage_artifacts(exporter_decode_entities($text));
    $text = preg_replace('/\s+/u', ' ', trim($text)) ?? '';
    return trim($text);
}

function exporter_terms(int $post_id, string $taxonomy): string {
    $terms = wp_get_post_terms($post_id, $taxonomy, ['fields' => 'names']);
    if (is_wp_error($terms) || !is_array($terms)) {
        return '';
    }
    return implode('; ', array_map('exporter_clean_metadata_text', array_map('strval', $terms)));
}

function exporter_first_text(int $post_id, string $taxonomy, array $meta_keys): string {
    $value = exporter_terms($post_id, $taxonomy);
    if ($value !== '') {
        return $value;
    }
    foreach ($meta_keys as $key) {
        $meta = get_post_meta($post_id, $key, true);
        if (is_string($meta) && trim($meta) !== '') {
            return exporter_clean_metadata_text($meta);
        }
    }
    return '';
}

function exporter_markdown_text(string $text): string {
    return exporter_clean_metadata_text($text);
}

function exporter_html_to_markdown(string $html): string {
    $html = preg_replace('/<(script|style)\b[^>]*>.*?<\/\1>/is', '', $html) ?? '';
    $html = preg_replace('/<h([1-6])\b[^>]*>(.*?)<\/h\1>/is', "\n\n## $2\n\n", $html) ?? '';
    $html = preg_replace('/<(strong|b)\b[^>]*>(.*?)<\/\1>/is', '**$2**', $html) ?? '';
    $html = preg_replace('/<(em|i)\b[^>]*>(.*?)<\/\1>/is', '*$2*', $html) ?? '';
    $html = preg_replace('/<br\s*\/?>/i', "\n", $html) ?? '';
    $html = preg_replace('/<li\b[^>]*>/i', "\n- ", $html) ?? '';
    $html = preg_replace('/<\/(p|div|blockquote|ul|ol|li)>/i', "\n\n", $html) ?? '';
    $html = preg_replace('/<(p|div|blockquote|ul|ol)\b[^>]*>/i', '', $html) ?? '';
    $html = strip_tags($html);
    $html = exporter_strip_carriage_artifacts(exporter_decode_entities($html));
    $html = str_replace("\r\n", "\n", $html);
    $lines = [];
    foreach (explode("\n", $html) as $line) {
        $lines[] = exporter_markdown_text($line);
    }
    $markdown = implode("\n", $lines);
    $markdown = preg_replace("/\n{3,}/", "\n\n", $markdown) ?? '';
    return trim($markdown);
}

function exporter_enclosure(int $post_id): array {
    $values = get_post_meta($post_id, 'enclosure', false);
    foreach (is_array($values) ? $values : [] as $value) {
        if (!is_string($value)) {
            continue;
        }
        $parts = array_map('trim', explode("\n", str_replace("\r", '', $value)));
        if (($parts[0] ?? '') !== '') {
            return [
                'url' => $parts[0],
                'size' => isset($parts[1]) && ctype_digit($parts[1]) ? (int) $parts[1] : null,
                'mime' => $parts[2] ?? null,
                'duration' => $parts[3] ?? null,
            ];
        }
    }
    return ['url' => null, 'size' => null, 'mime' => null, 'duration' => null];
}

function exporter_duration_ms(mixed $value): ?int {
    if (!is_string($value) && !is_int($value)) {
        return null;
    }
    $text = trim((string) $value);
    if ($text === '') {
        return null;
    }
    if (ctype_digit($text)) {
        return ((int) $text) * 1000;
    }
    if (!preg_match('/^(?:(\d+):)?([0-5]?\d):([0-5]\d)$/', $text, $match)) {
        return null;
    }
    $hours = isset($match[1]) && $match[1] !== '' ? (int) $match[1] : 0;
    $minutes = (int) $match[2];
    $seconds = (int) $match[3];
    if (!isset($match[1]) || $match[1] === '') {
        return ($minutes * 60 + $seconds) * 1000;
    }
    return ($hours * 3600 + $minutes * 60 + $seconds) * 1000;
}


function exporter_gmt_timestamp(string $value, ?string $fallback = null): int {
    $value = trim($value);
    if ($value === '' || str_starts_with($value, '0000-00-00')) {
        $value = trim((string) $fallback);
    }
    if ($value === '' || str_starts_with($value, '0000-00-00')) {
        return 0;
    }
    $parsed = date_create_immutable($value, new DateTimeZone('UTC'));
    return $parsed instanceof DateTimeImmutable ? $parsed->getTimestamp() : 0;
}

function exporter_post_dates(object $post): array {
    // Returns ['gmt' => GMT datetime string for timestamps, 'date' => service day or null].
    // When WordPress never stored a GMT time (0000-00-00), the service day must come
    // from the local post_date: deriving it back from the converted GMT would shift
    // evening services onto the wrong day.
    $gmt = trim((string) ($post->post_date_gmt ?? ''));
    if ($gmt !== '' && !str_starts_with($gmt, '0000-00-00')) {
        return ['gmt' => $gmt, 'date' => null];
    }
    $local = trim((string) ($post->post_date ?? ''));
    if ($local === '' || str_starts_with($local, '0000-00-00')) {
        return ['gmt' => '', 'date' => null];
    }
    $service_date = substr($local, 0, 10);
    if (function_exists('get_gmt_from_date')) {
        $converted = get_gmt_from_date($local);
        if (is_string($converted)) {
            $converted = trim($converted);
            if ($converted !== '' && !str_starts_with($converted, '0000-00-00')) {
                return ['gmt' => $converted, 'date' => $service_date];
            }
        }
    }
    return ['gmt' => $local, 'date' => $service_date];
}

function exporter_local_audio(string $url, ?string $audio_dir): ?array {
    if ($audio_dir === null || $url === '') {
        return null;
    }
    $path = wp_parse_url($url, PHP_URL_PATH);
    if (!is_string($path) || $path === '') {
        return null;
    }
    $base = rawurldecode(basename($path));
    if ($base === '' || str_contains($base, '..')) {
        return null;
    }
    $file = rtrim($audio_dir, DIRECTORY_SEPARATOR) . DIRECTORY_SEPARATOR . $base;
    if (!is_file($file)) {
        return null;
    }
    $size = filesize($file);
    if ($size === false || $size <= 0) {
        return null;
    }
    $mime = function_exists('mime_content_type') ? mime_content_type($file) : false;
    if (!is_string($mime) || $mime === '') {
        $mime = str_ends_with(strtolower($base), '.mp3') ? 'audio/mpeg' : null;
    }
    return ['size' => $size, 'mime' => $mime, 'path' => $file];
}

$wp_load = exporter_option_value($argv, 'wp-load');
if ($wp_load === null || !is_file($wp_load)) {
    exporter_usage();
    exporter_error("A readable --wp-load=<path> is required.\n");
    exit(1);
}

require_once $wp_load;

$out_path = exporter_option_value($argv, 'out');
$audio_base_url = exporter_option_value($argv, 'audio-base-url');
$audio_dir = exporter_option_value($argv, 'audio-dir');
$skip_georg = exporter_has_flag($argv, 'skip-georg-published');
$exclude_podcast = exporter_has_flag($argv, 'exclude-podcast-excluded');

$posts = get_posts([
    'post_type' => 'ctc_sermon',
    'post_status' => 'publish',
    'posts_per_page' => -1,
    'orderby' => 'date',
    'order' => 'ASC',
]);

$exported = 0;
$skipped = 0;
$lines = [];
foreach ($posts as $post) {
    $post_id = (int) $post->ID;
    if ($skip_georg && get_post_meta($post_id, '_georg_publication_key', true)) {
        $skipped++;
        continue;
    }
    if ((string) $post->post_password !== '') {
        $skipped++;
        continue;
    }
    if ($exclude_podcast && (string) get_post_meta($post_id, '_ctc_sermon_podcast_exclude', true) === '1') {
        $skipped++;
        continue;
    }

    $enclosure = exporter_enclosure($post_id);
    $audio = get_post_meta($post_id, '_ctc_sermon_audio', true);
    $audio_url = is_string($audio) && trim($audio) !== '' ? trim($audio) : $enclosure['url'];
    if (is_string($audio_url) && $audio_url !== '' && $audio_base_url !== null) {
        $path = wp_parse_url($audio_url, PHP_URL_PATH);
        $filename = is_string($path) ? rawurldecode(basename($path)) : '';
        if ($filename !== '') {
            $audio_url = rtrim($audio_base_url, '/') . '/' . rawurlencode($filename);
        }
    }
    $local = is_string($audio_url) ? exporter_local_audio($audio_url, $audio_dir) : null;
    $size = $local['size'] ?? $enclosure['size'];
    $mime = $local['mime'] ?? $enclosure['mime'];
    $duration_ms = exporter_duration_ms($enclosure['duration']);
    foreach (['_ctc_sermon_duration', 'ctc_sermon_duration', '_ctc_sermon_audio_duration'] as $duration_key) {
        if ($duration_ms === null) {
            $duration_ms = exporter_duration_ms(get_post_meta($post_id, $duration_key, true));
        }
    }

    $permalink = get_permalink($post_id);
    $permalink = is_string($permalink) ? $permalink : '';
    $feed_guid = is_string($post->guid) && $post->guid !== '' ? $post->guid : $permalink;
    $source_paths = [];
    $permalink_path = wp_parse_url($permalink, PHP_URL_PATH);
    if (is_string($permalink_path) && str_starts_with($permalink_path, '/')) {
        $source_paths[] = $permalink_path;
    }
    foreach ((array) get_post_meta($post_id, '_wp_old_slug', false) as $old_slug) {
        if (!is_string($old_slug) || $old_slug === '') {
            continue;
        }
        $old_path = null;
        $current_slug = trim((string) $post->post_name, '/');
        if (is_string($permalink_path) && $current_slug !== '') {
            $position = strrpos($permalink_path, $current_slug);
            if ($position !== false) {
                $old_path = substr($permalink_path, 0, $position) . trim($old_slug, '/') . '/';
            }
        }
        if ($old_path === null) {
            $old_path = '/sermons/' . trim($old_slug, '/') . '/';
        }
        if (!in_array($old_path, $source_paths, true)) {
            $source_paths[] = $old_path;
        }
    }

    $post_dates = exporter_post_dates($post);
    $gmt_timestamp = exporter_gmt_timestamp($post_dates['gmt']);
    $row = [
        'legacy_id' => 'wp-ctc-' . $post_id,
        'date' => $post_dates['date'] ?? gmdate('Y-m-d', $gmt_timestamp),
        'title' => exporter_clean_metadata_text((string) get_the_title($post_id)),
        'preacher' => exporter_first_text($post_id, 'ctc_sermon_speaker', ['ctc_sermon_speaker', '_ctc_sermon_speaker']),
        'series' => exporter_first_text($post_id, 'ctc_sermon_series', ['ctc_sermon_series', '_ctc_sermon_series']),
        'scripture' => exporter_first_text($post_id, 'ctc_sermon_book', ['ctc_sermon_book', '_ctc_sermon_book']),
        'transcript_markdown' => exporter_html_to_markdown((string) $post->post_content),
        'published_at' => gmdate('c', $gmt_timestamp),
        'feed_guid' => $feed_guid !== '' ? $feed_guid : null,
        'source_paths' => array_values($source_paths),
    ];
    if (is_string($audio_url) && $audio_url !== '') {
        $row['url'] = $audio_url;
        if (is_int($size)) {
            $row['size'] = $size;
        }
        if (is_string($mime) && $mime !== '') {
            $row['mime'] = $mime;
        }
        if (is_int($duration_ms)) {
            $row['duration_ms'] = $duration_ms;
        }
    }
    foreach (['preacher', 'series', 'scripture', 'transcript_markdown'] as $key) {
        if ($row[$key] === '') {
            unset($row[$key]);
        }
    }
    $json = json_encode($row, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
    if (is_string($json)) {
        $lines[] = $json;
        $exported++;
    }
}

$output = implode("\n", $lines) . ($lines ? "\n" : '');
if ($out_path !== null) {
    if (file_put_contents($out_path, $output) === false) {
        exporter_error("Could not write {$out_path}\n");
        exit(1);
    }
} else {
    echo $output;
}
exporter_error("Exported {$exported} ctc_sermon post(s); skipped {$skipped}.\n");
