#!/bin/bash
# Tells you through Unraid's notifications when your room is missing from Eden's
# public lobby, and again when it is back. A room can drop off the list while its
# container keeps running, so this looks at the list itself, as a player would.
#
# Unraid: User Scripts > Add New Script, paste this file, schedule "Custom" with
# */15 * * * *
#
# CONTAINER is the room's container; its ROOM_NAME and WEB_API_URL are used.
export CONTAINER="${CONTAINER:-eden-room-server}"
php <<'PHP'
<?php
// Settings for tests: another list, name, notify command, state file or wait.
$notify = getenv('NOTIFY') ?: '/usr/local/emhttp/webGui/scripts/notify';
$stateFile = getenv('STATE_FILE') ?: '/tmp/eden-lobby-alert.json';
$wait = getenv('RECHECK_SECONDS') === false ? 120 : (int)getenv('RECHECK_SECONDS');
$container = getenv('CONTAINER');

/** The container as Docker describes it, or null when there is none. */
$inspect = fn() => json_decode((string)shell_exec('docker inspect ' . escapeshellarg($container) . ' 2>/dev/null'), true)[0] ?? null;
$found = $inspect();
if (!$found) { // An update removes the container before it makes the new one
    sleep($wait);
    $found = $inspect();
}
$env = [];
foreach ($found['Config']['Env'] ?? [] as $line) {
    [$key, $value] = explode('=', $line, 2) + [1 => ''];
    $env[$key] = $value;
}
$name = getenv('ROOM') ?: ($env['ROOM_NAME'] ?? '');
$list = getenv('LOBBY') ?: rtrim($env['WEB_API_URL'] ?? '', '/') . '/lobby';

$state = json_decode((string)@file_get_contents($stateFile), true) ?: [];
$state += ['gone' => 0, 'unread' => 0, 'unread_told' => false]; // Times; 0 = it isn't

/** Whether the list names the room; null when the list can't be read. */
$listed = function () use ($list, $name) {
    $curl = curl_init($list);
    curl_setopt_array($curl, [CURLOPT_RETURNTRANSFER => true, CURLOPT_TIMEOUT => 30, CURLOPT_FOLLOWLOCATION => true]);
    $body = curl_exec($curl);
    $rooms = curl_getinfo($curl, CURLINFO_RESPONSE_CODE) === 200 ? (json_decode((string)$body, true)['rooms'] ?? null) : null;
    return is_array($rooms) ? in_array(trim($name), array_map(fn($room) => trim($room['name'] ?? ''), $rooms), true) : null;
};
$tell = function ($subject, $text) use ($notify) {
    echo "$subject: $text\n";
    // "warning" reaches the same places for both messages; many setups send "normal" nowhere.
    passthru(escapeshellarg($notify) . ' -e ' . escapeshellarg('Eden room') . ' -s ' . escapeshellarg($subject)
        . ' -d ' . escapeshellarg($text) . ' -i warning');
};
$length = function ($seconds) {
    $minutes = max(1, (int)round($seconds / 60));
    return $minutes === 1 ? '1 minute' : ($minutes < 120 ? "$minutes minutes" : ($minutes < 2880 ? round($minutes / 60) . ' hours' : round($minutes / 1440) . ' days'));
};

$now = time();
if (!$found) {
    $here = false;
} elseif (empty($env['WEB_API_URL']) && !getenv('LOBBY')) {
    echo "$container is a private room (no WEB_API_URL): nothing to check.\n";
    exit(0);
} else {
    $here = $listed();
    if ($here === false) { // It may just be starting: look twice
        sleep($wait);
        $here = $listed();
    }
}

if ($here === null) {
    // The list itself doesn't answer. That says nothing about the room, so only a long silence counts.
    $state['unread'] = $state['unread'] ?: $now;
    echo "Can't read the lobby list.\n";
    if (!$state['unread_told'] && $now - $state['unread'] >= 6 * 3600) {
        $state['unread_told'] = true;
        $tell('Eden room: the lobby does not answer', 'The public room list has not answered for ' . $length($now - $state['unread'])
            . ', so nobody can see any room there. Nothing to do on your side unless Eden moved it (WEB_API_URL).');
    }
} else {
    $state['unread'] = 0;
    $state['unread_told'] = false;
    if (!$here && !$state['gone']) {
        $state['gone'] = $now;
        $running = !$found ? "The container $container does not exist."
            : (empty($found['State']['Running']) ? 'Its container is stopped: start it on the Docker page.'
                : 'Its container is running. When nobody is playing, restart it on the Docker page.');
        $tell('Eden room is not in the lobby', "Players can't find your room in Eden's public list. $running");
    } elseif ($here && $state['gone']) {
        $tell('Eden room is back in the lobby', 'Players can find it again. It was missing for about ' . $length($now - $state['gone']) . '.');
        $state['gone'] = 0;
    } else {
        echo $here ? "The room is in the lobby.\n" : "The room is still not in the lobby.\n";
    }
}
file_put_contents($stateFile, json_encode($state));
PHP
