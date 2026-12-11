<?php

ini_set('display_errors', '0');
const KEY = 'CHANGE_ME';
const URL = 'https://example.com/api/upload.php';
const DATA = '/var/lib/photobooth';
const MAX_SIZE = 20 * 1024 * 1024;
const CHUNK_SIZE = 1024 * 1024;

function reply(array $body, int $code = 200): never {
    http_response_code($code);
    header('Content-Type: application/json');
    header('Cache-Control: no-store');
    echo json_encode($body, JSON_UNESCAPED_SLASHES);
    exit;
}

function fail(string $error, int $code): never {
    reply(['error' => $error, 'message' => $error], $code);
}

if (KEY === 'CHANGE_ME') fail('configure_server', 503);
if (!is_dir(DATA) && !mkdir(DATA, 0700, true) && !is_dir(DATA)) fail('storage_error', 500);

// The public secret link serves only a completed JPEG, never partial bytes.
if (isset($_GET['photo'])) {
    $id = (string) $_GET['photo'];
    if (!preg_match('/^[a-f0-9]{64}$/D', $id)) fail('photo_not_found', 404);
    $file = DATA . "/$id.jpg";
    $ready = is_file($file);
    $pending = is_file(DATA . "/$id.json");
    if (isset($_GET['status'])) {
        reply(['status' => $ready ? 'completed' : ($pending ? 'uploading' : 'unavailable')]);
    }
    if ($ready) {
        header('Content-Type: image/jpeg');
        header('X-Content-Type-Options: nosniff');
        header('Content-Length: ' . filesize($file));
        header('Content-Disposition: ' . (isset($_GET['download']) ? 'attachment' : 'inline') . '; filename="photo.jpg"');
        readfile($file);
        exit;
    }
    if (!$pending) fail('photo_not_found', 404);
    header('Content-Type: text/html; charset=utf-8');
    header('Cache-Control: no-store');
    echo '<!doctype html><meta name="viewport" content="width=device-width">';
    echo '<noscript><meta http-equiv="refresh" content="5"></noscript><p>Photo en cours de transfert...</p>';
    echo '<script>let delay=3000;async function check(){try{const r=await fetch(location.href+"&status=1",{cache:"no-store"});if(!r.ok)throw Error();const s=await r.json();if(s.status==="completed"){location.reload();return}if(s.status==="unavailable"){document.body.textContent="Photo indisponible";return}delay=3000}catch(e){delay=Math.min(delay*2,30000)}setTimeout(check,delay)}setTimeout(check,delay)</script>';
    exit;
}

if (!hash_equals('Bearer ' . KEY, $_SERVER['HTTP_AUTHORIZATION'] ?? '')) fail('unauthorized', 401);
$method = $_SERVER['REQUEST_METHOD'];
$initializing = $method === 'POST' && !isset($_GET['upload_id']);
if ($initializing) {
    $input = json_decode(file_get_contents('php://input', false, null, 0, 4096), true);
    if (!is_array($input)
        || !is_string($input['client_id'] ?? null)
        || !preg_match('/^[a-zA-Z0-9-]{1,128}$/D', $input['client_id'])
        || !is_int($input['size'] ?? null) || $input['size'] <= 0
        || !is_string($input['sha256'] ?? null)
        || !preg_match('/^[a-f0-9]{64}$/D', $input['sha256'])) fail('invalid_metadata', 422);
    if ($input['size'] > MAX_SIZE) fail('too_large', 413);
    $id = hash_hmac('sha256', $input['client_id'], KEY);
} else {
    $id = (string) ($_GET['upload_id'] ?? '');
    if (!preg_match('/^[a-f0-9]{64}$/D', $id)) fail('upload_not_found', 404);
}

// Lock across metadata, appends and finalization, including simultaneous retries.
$lock = fopen(DATA . "/$id.lock", 'c');
if (!$lock) fail('storage_error', 500);
if (!flock($lock, LOCK_EX | LOCK_NB)) {
    header('Retry-After: 2');
    fail('upload_busy', 409);
}
$meta = DATA . "/$id.json";
$part = DATA . "/$id.part";
$photo = DATA . "/$id.jpg";
if (is_file($meta)) {
    $state = json_decode(file_get_contents($meta), true);
    if (!is_array($state)) fail('storage_error', 500);
    if ($initializing) {
        foreach (['client_id', 'size', 'sha256'] as $field) {
            if ($state[$field] !== $input[$field]) fail('metadata_conflict', 409);
        }
    }
} elseif ($initializing) {
    $state = array_intersect_key($input, array_flip(['client_id', 'size', 'sha256']));
    // Atomic metadata publication makes initialization safe to replay.
    if (file_put_contents($meta . '.tmp', json_encode($state)) === false
        || !rename($meta . '.tmp', $meta)) fail('storage_error', 500);
} else {
    fail('upload_not_found', 404);
}

clearstatcache();
$offset = is_file($part) ? filesize($part) : 0;
if (!is_file($photo) && $method === 'PUT') {
    if (strtolower(trim(explode(';', $_SERVER['CONTENT_TYPE'] ?? '')[0])) !== 'application/octet-stream') fail('invalid_content_type', 415);
    $requested = $_SERVER['HTTP_UPLOAD_OFFSET'] ?? '';
    if (!ctype_digit($requested) || (int) $requested !== $offset) fail('offset_conflict', 409);
    // Bound the read even when the caller omits Content-Length or lies about it.
    $block = file_get_contents('php://input', false, null, 0, CHUNK_SIZE + 1);
    $length = $block === false ? 0 : strlen($block);
    if (!$length || $length > CHUNK_SIZE || $offset + $length > $state['size']
        || (isset($_SERVER['CONTENT_LENGTH']) && (int) $_SERVER['CONTENT_LENGTH'] !== $length)) fail('invalid_chunk', 400);
    if (file_put_contents($part, $block, FILE_APPEND) !== $length) fail('storage_error', 500);
    $offset += $length;
} elseif (!is_file($photo) && $method === 'POST' && !$initializing) {
    if (($_GET['action'] ?? '') !== 'complete') fail('invalid_action', 400);
    if ($offset !== $state['size']) fail('upload_incomplete', 409);
    if (!hash_equals($state['sha256'], hash_file('sha256', $part))) {
        if (!unlink($part)) fail('storage_error', 500);
        fail('checksum_mismatch', 422);
    }
    $image = @getimagesize($part);
    if (!$image || $image[2] !== IMAGETYPE_JPEG || $image[0] * $image[1] > 100000000) {
        if (!unlink($part)) fail('storage_error', 500);
        fail('invalid_image', 422);
    }
    if (!rename($part, $photo)) fail('storage_error', 500);
} elseif (!$initializing && $method !== 'GET' && !is_file($photo)) {
    fail('method_not_allowed', 405);
}

$completed = is_file($photo);
$result = $state + [
    'upload_id' => $id,
    'chunk_size' => CHUNK_SIZE,
    'status' => $completed ? 'completed' : 'uploading',
    'photo_url' => URL . '?photo=' . $id,
    'offset' => $completed ? $state['size'] : $offset,
    'expires_at' => null,
];
if ($completed) $result['photo_id'] = $id;
reply($result);
