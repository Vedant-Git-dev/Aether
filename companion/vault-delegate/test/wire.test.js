import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { canonical, decode, Denied, openPackage, read, refs, useCase, verify } from "../src/wire.js";

const vector = JSON.parse(await readFile(
  new URL("../../../tests/vault/vectors/kotlin/es256_kotlin.json", import.meta.url),
  "utf8",
));

function request(payload) {
  return new Request("https://example.test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: payload,
  });
}

test("Web Crypto verifies Kotlin's detached ES256 encoding and rejects tampering", async () => {
  assert.deepEqual(await verify(vector.envelope, vector.public), vector.body);
  await assert.rejects(
    verify({ ...vector.envelope, body: { ...vector.body, epoch: vector.body.epoch + 1 } }, vector.public),
    { message: "bad_signature" },
  );
});

test("strict canonical encoding rejects duplicate and ambiguous fields", async () => {
  assert.deepEqual(await read(request(canonical({ sequence: 1, v: 1 }))), { sequence: 1, v: 1 });
  for (const value of [
    '{"v":1,"v":1}', '{"v":1.0}', '{"v":1e0}', '{"v":01}', '{"v":-0}', '{"v":1,"sequence":1}',
    '{"v":1}{}', '{"v":1,"\\u0076":1}', '{ "v": 1 }',
  ]) {
    await assert.rejects(read(request(value)), Denied);
  }
  await assert.rejects(read(request("x".repeat(33_000))), { status: 413 });
});

test("scope cannot include duplicate refs, maintenance, or undeclared categories", () => {
  const operations = { cat: "operations", ver: 1 };
  assert.equal(useCase("panel.alerts", refs([operations])), "panel_read");
  assert.throws(() => refs([operations, operations]), Denied);
  assert.throws(() => refs([{ ...operations, ver: 1.5 }]), Denied);
  assert.throws(() => useCase("panel.alerts", [{ cat: "credentials", ver: 1 }]), Denied);
  assert.throws(() => useCase("vault.rotation", []), Denied);
  assert.throws(() => useCase("panel.credential_set", []), Denied);
  assert.throws(() => decode("AA==", 1), Denied);
});


test("Worker HPKE opens an owner-signed Kotlin authorization package", async () => {
  const fixture = JSON.parse(await readFile(
    new URL("../../../tests/vault/vectors/kotlin/delegate_package.json", import.meta.url), "utf8",
  ));
  const { box, ...header } = await verify(fixture.envelope, fixture.phone_public);
  const expected = JSON.parse(new TextDecoder().decode(decode(fixture.plaintext)));
  assert.deepEqual(await openPackage(fixture.recipient_private, header, box), expected.keys);
  await assert.rejects(openPackage(fixture.recipient_private, { ...header, epoch: 2 }, box));
});
