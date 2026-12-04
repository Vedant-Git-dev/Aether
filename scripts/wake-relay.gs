// Google Apps Script web app for forwarding opaque Firebase wake hints.
const OAUTH_URL = "https://oauth2.googleapis.com/token";
const FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging";
const TOPIC = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/;
const DEVICE_TOKEN = /^[A-Za-z0-9_.:-]{32,512}$/;
const TOKEN_KEY = "fcm-access-token";
const WINDOW_SECONDS = 60;
const WAKES_PER_WINDOW = 120;
const WAKES_PER_TOPIC = 12;

function doGet() {
  return ContentService.createTextOutput(JSON.stringify({ device_wakes: true }))
    .setMimeType(ContentService.MimeType.JSON);
}

function doPost(event) {
  try {
    const raw = event.postData.contents;
    if (raw.length > 550) return reply(false);
    const request = JSON.parse(raw);
    if (!request || typeof request !== "object") return reply(false);
    const notice = request.notice === true;
    const direct = Object.prototype.hasOwnProperty.call(request, "token");
    const target = direct ? request.token : request.topic;
    if (Object.keys(request).length !== (notice ? 2 : 1) || typeof target !== "string" || target.trim() !== target ||
        !(direct ? DEVICE_TOKEN : TOPIC).test(target) || !admit(target)) return reply(false);

    const account = JSON.parse(
      PropertiesService.getScriptProperties().getProperty("FCM_SERVICE_ACCOUNT")
    );
    const token = accessToken(account);
    const project = account.project_id;
    if (!/^[a-z0-9-]+$/.test(project)) return reply(false);
    const result = UrlFetchApp.fetch(
      "https://fcm.googleapis.com/v1/projects/" + project + "/messages:send",
      {
        method: "post",
        contentType: "application/json",
        headers: { Authorization: "Bearer " + token },
        payload: JSON.stringify({
          message: {
            [direct ? "token" : "topic"]: target,
            data: { wake: Utilities.getUuid(), ...(notice ? { notice: "1" } : {}) },
            android: { ttl: "30s",
              ...(!direct && !notice ? { collapse_key: "vault" } : {}),
              ...(notice ? { priority: "high" } : {}),
            },
          },
        }),
        followRedirects: false,
        muteHttpExceptions: true,
      }
    );
    const status = result.getResponseCode();
    if (status === 401) CacheService.getScriptCache().remove(TOKEN_KEY);
    return reply(status === 200);
  } catch (_) {
    return reply(false);
  }
}

function reply(ok) {
  return ContentService.createTextOutput(JSON.stringify({ ok }))
    .setMimeType(ContentService.MimeType.JSON);
}

function admit(target) {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(500)) return false;
  try {
    const cache = CacheService.getScriptCache();
    const minute = Math.floor(Date.now() / (WINDOW_SECONDS * 1000));
    const globalKey = "wake-count:" + minute;
    const targetDigest = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, target);
    const topicKey = globalKey + ":" + base64url(targetDigest);
    const counts = cache.getAll([globalKey, topicKey]);
    const globalCount = Number(counts[globalKey] || 0);
    const topicCount = Number(counts[topicKey] || 0);
    if (globalCount >= WAKES_PER_WINDOW || topicCount >= WAKES_PER_TOPIC) return false;
    cache.putAll({
      [globalKey]: String(globalCount + 1),
      [topicKey]: String(topicCount + 1),
    }, WINDOW_SECONDS);
    return true;
  } finally {
    lock.releaseLock();
  }
}

function base64url(input) {
  return Utilities.base64EncodeWebSafe(input).replace(/=+$/, "");
}

function accessToken(account) {
  const cache = CacheService.getScriptCache();
  const saved = cache.get(TOKEN_KEY);
  if (saved) return saved;
  const now = Math.floor(Date.now() / 1000);
  const header = base64url(JSON.stringify({ alg: "RS256", typ: "JWT" }));
  const claims = base64url(JSON.stringify({
    iss: account.client_email,
    scope: FCM_SCOPE,
    aud: OAUTH_URL,
    iat: now,
    exp: now + 3600,
  }));
  const body = header + "." + claims;
  const signature = Utilities.computeRsaSha256Signature(body, account.private_key);
  const response = UrlFetchApp.fetch(OAUTH_URL, {
    method: "post",
    payload: {
      grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer",
      assertion: body + "." + base64url(signature),
    },
    followRedirects: false,
    muteHttpExceptions: true,
  });
  if (response.getResponseCode() !== 200) throw new Error("Firebase authorization failed.");
  const token = JSON.parse(response.getContentText());
  const lifetime = Math.min(3600, Number(token.expires_in)) - 60;
  if (lifetime > 0) cache.put(TOKEN_KEY, token.access_token, lifetime);
  return token.access_token;
}
