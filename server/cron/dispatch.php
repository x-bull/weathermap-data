<?php
// Hourly trigger for the GitHub Actions workflows (weather map data + electricity spot prices).
// Called by the WEDOS cron as  https://wedevplay.com/cron/dispatch.php?key=<KEY>
// The GitHub token and the key live in secret.php (not readable over the web).

header('Content-Type: text/plain; charset=utf-8');
header('Cache-Control: no-store');

$cfg = require __DIR__ . '/secret.php';   // ['key' => '...', 'token' => 'github_pat_...']
if (!isset($_GET['key']) || !hash_equals($cfg['key'], (string)$_GET['key'])) {
    http_response_code(403);
    exit("forbidden\n");
}

// Workflows started every hour: weather maps and electricity spot prices (Spot Price app).
$workflows = [
    'weather-data.yml' => ['ref' => 'main', 'inputs' => ['full' => 'false']],
    'spot-data.yml' => ['ref' => 'main'],
];
$codes = [];
foreach ($workflows as $wf => $payload) {
    $ch = curl_init("https://api.github.com/repos/x-bull/weathermap-data/actions/workflows/$wf/dispatches");
    curl_setopt_array($ch, [
        CURLOPT_POST => true,
        CURLOPT_POSTFIELDS => json_encode($payload),
        CURLOPT_HTTPHEADER => [
            'Accept: application/vnd.github+json',
            'Authorization: Bearer ' . $cfg['token'],
            'X-GitHub-Api-Version: 2022-11-28',
            'User-Agent: wedevplay-cron',
            'Content-Type: application/json',
        ],
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT => 20,
    ]);
    $body = curl_exec($ch);
    $code = curl_getinfo($ch, CURLINFO_HTTP_CODE);
    $err = curl_error($ch);
    curl_close($ch);
    $codes[$wf] = $code;
    // GitHub answers 204 No Content when the run was queued.
    $line = gmdate('Y-m-d H:i:s') . " $wf $code" . ($err ? " $err" : '') . ($code !== 204 ? ' ' . substr((string)$body, 0, 200) : '') . "\n";
    @file_put_contents(__DIR__ . '/dispatch.log', $line, FILE_APPEND);
}
// keep the log small
if (@filesize(__DIR__ . '/dispatch.log') > 50000) {
    $lines = @file(__DIR__ . '/dispatch.log');
    @file_put_contents(__DIR__ . '/dispatch.log', implode('', array_slice($lines, -200)));
}
$ok = true;
foreach ($codes as $c) { if ($c !== 204) $ok = false; }
http_response_code($ok ? 200 : 502);
echo $ok ? "ok\n" : "error " . json_encode($codes) . "\n";
