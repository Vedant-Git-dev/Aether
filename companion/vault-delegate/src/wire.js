import { Aes256Gcm, CipherSuite, DhkemX25519HkdfSha256, HkdfSha256 } from "@hpke/core";
import canonicalize from "canonicalize";
import registry from "../../../src/aether/vault/use_cases.v1.json" with { type: "json" };
import policy from "../../../src/aether/vault/policy.v1.json" with { type: "json" };

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const es256 = { name: "ECDSA", namedCurve: "P-256" };
const signature = { name: "ECDSA", hash: "SHA-256" };
const suite = new CipherSuite({
  kem: new DhkemX25519HkdfSha256(), kdf: new HkdfSha256(), aead: new Aes256Gcm(),
});
export const maximumWire = 32 * 1024;
export const maximumKeys = 64;
export const maximumTasks = 100_000;
export const maximumSeconds = 7 * 24 * 3600;

export class Denied extends Error {
  constructor(code = "bad_field", status = 400) {
    super(code);
    this.status = status;
  }
}

export function check(condition, code, status) {
  if (!condition) throw new Denied(code, status);
}

export function exact(object, fields) {
  check(object && typeof object === "object" && !Array.isArray(object));
  check(Object.keys(object).length === fields.length &&
    fields.every((field) => Object.hasOwn(object, field)));
  return object;
}

export function integer(value, min, max = Number.MAX_SAFE_INTEGER) {
  check(Number.isSafeInteger(value) && value >= min && value <= max);
}

export function base64(bytes) {
  let text = "";
  for (const byte of new Uint8Array(bytes)) text += String.fromCharCode(byte);
  return btoa(text).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

export function decode(value, size) {
  check(typeof value === "string" && /^[A-Za-z0-9_-]+$/.test(value));
  const bytes = Uint8Array.from(atob(value.replaceAll("-", "+").replaceAll("_", "/")), (c) => c.charCodeAt(0));
  check((size === undefined || bytes.length === size) && base64(bytes) === value);
  return bytes;
}

export function canonical(value) {
  return encoder.encode(canonicalize(value));
}

function parse(bytes) {
  let value;
  try {
    const text = decoder.decode(bytes);
    value = JSON.parse(text);
    // Repeated fields, alternate encodings, and noncanonical numeric spellings fail here.
    check(canonicalize(value) === text);
  } catch (error) {
    if (error instanceof Denied) throw error;
    throw new Denied();
  }
  return value;
}

export async function read(request) {
  check(request.headers.get("Content-Type") === "application/json");
  check(request.body, "bad_field");
  const reader = request.body.getReader();
  const bytes = new Uint8Array(maximumWire);
  let length = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      check(length + value.length <= bytes.length, "bad_field", 413);
      bytes.set(value, length);
      length += value.length;
    }
    return parse(bytes.subarray(0, length));
  } finally {
    await reader.cancel();
  }
}

export async function digest(bytes) {
  return base64(await crypto.subtle.digest("SHA-256", bytes));
}

async function protectedHeader(rawPublic) {
  return base64(canonical({ alg: "ES256", kid: await digest(rawPublic) }));
}

function signedInput(protectedValue, body) {
  return encoder.encode(`${protectedValue}.${base64(canonical(body))}`);
}

export async function verify(envelope, publicValue) {
  exact(envelope, ["body", "protected", "signature"]);
  const raw = decode(publicValue, 65);
  check(envelope.protected === await protectedHeader(raw), "bad_signature", 403);
  const key = await crypto.subtle.importKey("raw", raw, es256, false, ["verify"]);
  check(await crypto.subtle.verify(signature, key, decode(envelope.signature, 64),
    signedInput(envelope.protected, envelope.body)), "bad_signature", 403);
  return envelope.body;
}

export async function sign(body, privateKey, publicValue) {
  const protectedValue = await protectedHeader(decode(publicValue, 65));
  const bytes = await crypto.subtle.sign(signature, privateKey, signedInput(protectedValue, body));
  return { body, protected: protectedValue, signature: base64(bytes) };
}

export function importSigner(raw) {
  return crypto.subtle.importKey("pkcs8", decode(raw), es256, false, ["sign"]);
}

export function refs(value) {
  check(Array.isArray(value) && value.length > 0 && value.length <= maximumKeys);
  let previous;
  for (const ref of value) {
    exact(ref, ["cat", "ver"]);
    check(["credentials", "ingress", "media", "memory", "operations", "workspace"].includes(ref.cat));
    integer(ref.ver, 1);
    check(!previous || previous.cat < ref.cat ||
      (previous.cat === ref.cat && previous.ver < ref.ver));
    previous = ref;
  }
  return value;
}

export function useCase(id, requested, permit = false) {
  check(typeof id === "string" && Object.hasOwn(registry.use_cases, id));
  const entry = registry.use_cases[id];
  const allowed = permit
    ? entry.operation === "credential_write" || ["vault.rotation", "vault.migration"].includes(id)
    : !["maintenance", "credential_write"].includes(entry.operation) && id !== "provider.oauth_callback";
  check(allowed && requested.every(({ cat }) => entry.categories.includes(cat) &&
      registry.operations[entry.operation].includes(cat)), "bad_scope", 403);
  return entry.operation;
}

export function taskTtl(ttl) {
  integer(ttl, policy.grant_ttl_min_seconds, policy.grant_ttl_max_seconds);
}

export function box(value) {
  exact(value, ["enc", "ct"]);
  decode(value.enc, 32);
  const ct = decode(value.ct);
  check(ct.length >= 16 && ct.length <= 8192);
}

export async function openPackage(privateValue, header, boxed) {
  const privateBytes = decode(privateValue, 32);
  let clear;
  try {
    const key = await suite.kem.deserializePrivateKey(privateBytes);
    const context = await suite.createRecipientContext({
      recipientKey: key, enc: decode(boxed.enc, 32),
      info: encoder.encode("aether/v1/delegate-package"),
    });
    clear = new Uint8Array(await context.open(decode(boxed.ct), canonical(header)));
    const { keys } = exact(parse(clear), ["keys"]);
    check(Array.isArray(keys) && keys.length === header.refs.length);
    for (const [index, entry] of keys.entries()) {
      exact(entry, ["cat", "ver", "key"]);
      check(entry.cat === header.refs[index].cat && entry.ver === header.refs[index].ver);
      decode(entry.key, 32).fill(0);
    }
    return keys;
  } finally {
    privateBytes.fill(0);
    clear?.fill(0);
  }
}

export async function sealLease(recipient, header, keys) {
  const key = await suite.kem.deserializePublicKey(decode(recipient, 32));
  const context = await suite.createSenderContext({
    recipientPublicKey: key, info: encoder.encode("aether/v1/delegate-lease"),
  });
  const clear = canonical({ keys });
  try {
    const ct = await context.seal(clear, canonical(header));
    return { enc: base64(context.enc), ct: base64(ct) };
  } finally {
    clear.fill(0);
  }
}
