import { DurableObject } from "cloudflare:workers";
import {
  base64, box, canonical, check, decode, Denied, digest, exact, importSigner, integer,
  maximumSeconds, maximumTasks, openPackage, read, refs, sealLease, sign, taskTtl, useCase, verify,
} from "./wire.js";

const common = ["v", "type", "vault", "device", "epoch", "manifest_digest", "grant", "sequence"];
const packageFields = [
  ...common, "audience", "server", "delegate_signer", "delegate_recipient", "iat", "exp",
  "task_limit", "use_cases", "refs", "box",
];
const issueFields = [
  ...common, "boot", "task", "request", "nonce", "epk", "iat", "accept_until", "ttl",
  "operation", "use_case", "refs", "job", "fingerprint",
];
const canonicalizeRefs = (value) => JSON.stringify(value.map(({ cat, ver }) => [cat, ver]));
const oldFields = [
  "v", "vault", "device", "epoch", "manifest_digest", "boot", "task", "request", "nonce", "refs",
];
const routes = new Set([
  "activate", "issue", "renew", "finish", "revoke", "status", "register",
  "permit", "permit_issue", "permit_status", "permit_finish",
]);
const now = () => Math.floor(Date.now() / 1000);
const response = (value, status = 200) => new Response(canonical(value), {
  status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
});

function failure(error) {
  if (error instanceof Denied) return response({ error: error.message }, error.status);
  return response({ error: "delegate_unavailable" }, 503);
}

export default {
  async fetch(request, env) {
    try {
      const { pathname, search } = new URL(request.url);
      const installation = JSON.parse(env.INSTALLATION);
      const route = pathname.split("/").at(-1);
      check(request.method === "POST" && !search && routes.has(route) &&
        pathname === `/v1/${installation.vault}/${route}`, "not_found", 404);
      return await env.VAULTS.getByName(installation.vault).fetch(request);
    } catch (error) {
      return failure(error);
    }
  },
};

export class VaultDelegate extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.installation = JSON.parse(env.INSTALLATION);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS authorization (
      singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
      sequence INTEGER NOT NULL,
      grant_id TEXT NOT NULL,
      digest TEXT,
      metadata TEXT,
      envelope TEXT,
      expires INTEGER NOT NULL,
      task_limit INTEGER,
      used INTEGER NOT NULL DEFAULT 0,
      state TEXT NOT NULL
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS schedule_wake (
      singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
      revision INTEGER NOT NULL, nonce TEXT NOT NULL, due INTEGER, attempts INTEGER NOT NULL,
      sequence INTEGER NOT NULL
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS lifecycle (
      sequence INTEGER PRIMARY KEY, metadata TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
      next_try INTEGER NOT NULL
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS permits (
      grant_id TEXT PRIMARY KEY, sequence INTEGER NOT NULL, digest TEXT NOT NULL,
      metadata TEXT NOT NULL, envelope TEXT, expires INTEGER NOT NULL,
      task_limit INTEGER NOT NULL DEFAULT 1, used INTEGER NOT NULL DEFAULT 0,
      state TEXT NOT NULL DEFAULT 'active'
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS admissions (
      job TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, scope TEXT NOT NULL,
      finished INTEGER NOT NULL DEFAULT 0
    )`);
  }

  current() {
    return this.sql.exec("SELECT * FROM authorization WHERE singleton = 1").toArray()[0];
  }

  permit(grant) {
    return this.sql.exec("SELECT * FROM permits WHERE grant_id = ?", grant).toArray()[0];
  }

  binding(body, type, fields) {
    exact(body, fields);
    check(body.v === 1 && body.type === type);
    const installation = this.installation;
    check(body.vault === installation.vault && body.device === installation.device,
      "bad_scope", 403);
    decode(body.vault, 16);
    decode(body.device, 16);
    decode(body.grant, 16);
    decode(body.manifest_digest, 32);
    integer(body.sequence, 1);
    integer(body.epoch, 1);
  }

  match(current, body) {
    check(current && body.sequence === current.sequence && body.grant === current.grant_id,
      "stale_generation", 409);
    const header = JSON.parse(current.metadata);
    if (header) {
      check(body.epoch === header.epoch && body.manifest_digest === header.manifest_digest,
        "stale_generation", 409);
    }
    return header;
  }

  async fetch(request) {
    try {
      const route = new URL(request.url).pathname.split("/").at(-1);
      const envelope = await read(request);
      const body = await verify(envelope, ["activate", "permit"].includes(route)
        ? this.installation.phone : this.installation.server);
      switch (route) {
        case "activate": return await this.activate(body, envelope);
        case "permit": return await this.activate(body, envelope, true);
        case "permit_status":
        case "permit_finish": return await this.permitControl(body, route);
        case "permit_issue":
        case "issue":
        case "renew": return await this.issue(body, route);
        case "register": return await this.register(body);
        case "status":
        case "finish":
        case "revoke": return await this.control(body, route);
        default: throw new Denied("not_found", 404);
      }
    } catch (error) {
      return failure(error);
    }
  }

  async envelope(body) {
    this.signer ??= importSigner(this.env.SIGNER_PRIVATE);
    return sign(body, await this.signer, this.installation.delegate_signer);
  }

  async signed(body) {
    return response(await this.envelope(body));
  }

  async snapshot(request, row = this.current()) {
    const time = now();
    const state = !row ? "setup_required" : row.state === "revoked" ? "revoked" :
      row.expires <= time ? "expired" : row.used === row.task_limit ? "exhausted" : "active";
    return this.signed({
      v: 1, type: "delegate_status", vault: request.vault,
      request_digest: await digest(canonical(request)), server_time: time,
      grant: row?.grant_id ?? null, sequence: row?.sequence ?? 0,
      exp: row?.expires ?? null, task_limit: row?.task_limit ?? null, used: row?.used ?? 0, state,
    });
  }

  async activate(body, envelope, permit = false) {
    this.binding(body, permit ? "delegate_permit" : "delegate_authorization",
      permit ? [...packageFields, "fingerprint"] : packageFields);
    const { box: boxed, ...header } = body;
    const installation = this.installation;
    check(body.audience === installation.audience &&
      body.server === await digest(decode(installation.server, 65)) &&
      body.delegate_signer === await digest(decode(installation.delegate_signer, 65)) &&
      body.delegate_recipient === await digest(decode(installation.delegate_recipient, 32)),
    "bad_scope", 403);
    integer(body.iat, 1, now() + 15);
    const duration = !permit ? maximumSeconds : body.use_cases?.[0] === "vault.migration" ? 300 : 90;
    integer(body.exp, body.iat + 1, body.iat + duration);
    check(body.exp > now(), "authorization_expired", 409);
    if (body.task_limit !== null) integer(body.task_limit, 1, maximumTasks);
    refs(body.refs);
    check(Array.isArray(body.use_cases) && body.use_cases.length &&
      body.use_cases.length <= 128 && body.use_cases.every((item, i) => !i || body.use_cases[i - 1] < item));
    if (permit) {
      check(body.task_limit === 1 && body.use_cases.length === 1);
      decode(body.fingerprint, 32);
      if (body.use_cases[0] === "vault.rotation") {
        check(body.refs.length === 2 && body.refs[0].cat === body.refs[1].cat, "bad_scope", 403);
      }
    }
    for (const item of body.use_cases) useCase(item, [], permit);
    for (const ref of body.refs) {
      check(body.use_cases.some((item) => {
        try {
          useCase(item, [ref], permit);
          return true;
        } catch (error) {
          if (!(error instanceof Denied)) throw error;
          return false;
        }
      }), "bad_scope", 403);
    }
    box(boxed);
    const hash = await digest(canonical(body));
    if (permit) {
      await openPackage(this.env.RECIPIENT_PRIVATE, header, boxed);
      this.ctx.storage.transactionSync(() => {
        check(body.exp > now(), "authorization_expired", 409);
        this.sql.exec("DELETE FROM permits WHERE expires <= ?", now());
        const previous = this.permit(body.grant);
        if (previous) {
          check(previous.digest === hash && previous.state === "active", "stale_generation", 409);
          return;
        }
        check(this.sql.exec("SELECT count(*) AS count FROM permits").one().count < 16, "conflict", 409);
        this.sql.exec(`INSERT INTO permits (grant_id, sequence, digest, metadata, envelope, expires)
          VALUES (?, ?, ?, ?, ?, ?)`, body.grant, body.sequence, hash, JSON.stringify(header),
        JSON.stringify(envelope), body.exp);
      });
      await this.ensureAlarm();
      return this.snapshot(body, this.permit(body.grant));
    }
    const current = this.current();
    if (current?.sequence === body.sequence) {
      check(current.state === "active" && current.digest === hash, "stale_generation", 409);
      await this.ensureAlarm();
      return this.snapshot(body);
    }
    check(!current || body.sequence > current.sequence, "stale_generation", 409);
    // Authenticate the package before replacing a working authorization.
    await openPackage(this.env.RECIPIENT_PRIVATE, header, boxed);
    this.ctx.storage.transactionSync(() => {
      const latest = this.current();
      check(body.exp > now(), "authorization_expired", 409);
      if (latest?.sequence === body.sequence && latest.state === "active" && latest.digest === hash) return;
      check(!latest || body.sequence > latest.sequence, "stale_generation", 409);
      this.sql.exec("DELETE FROM admissions");
      this.sql.exec("DELETE FROM lifecycle");
      this.sql.exec("DELETE FROM schedule_wake");
      this.sql.exec(`INSERT OR REPLACE INTO authorization
        (singleton, sequence, grant_id, digest, metadata, envelope, expires, task_limit, state)
        VALUES (1, ?, ?, ?, ?, ?, ?, ?, 'active')`,
      body.sequence, body.grant, hash, JSON.stringify(header), JSON.stringify(envelope),
      body.exp, body.task_limit);
    });
    await this.ensureAlarm();
    return this.snapshot(body);
  }

  async ensureAlarm() {
    const current = this.current();
    const wake = this.sql.exec("SELECT due FROM schedule_wake WHERE singleton = 1").toArray()[0];
    const lifecycle = this.sql.exec("SELECT min(next_try) AS due FROM lifecycle").one();
    const permits = this.sql.exec("SELECT min(expires) AS due FROM permits").one();
    const deadlines = [current?.state === "active" ? current.expires : null, wake?.due, lifecycle.due, permits.due]
      .filter(Number.isSafeInteger);
    if (deadlines.length) await this.ctx.storage.setAlarm(Math.max(Date.now(), Math.min(...deadlines) * 1000));
    else await this.ctx.storage.deleteAlarm();
  }

  async register(body) {
    this.binding(body, "delegate_register", [...common, "revision", "nonce", "due"]);
    integer(body.revision, 1);
    decode(body.nonce, 32);
    if (body.due !== null) integer(body.due, 1);
    this.ctx.storage.transactionSync(() => {
      const current = this.current();
      this.match(current, body);
      check(current.state === "active" && current.expires > now(), "authorization_expired", 409);
      const prior = this.sql.exec("SELECT revision, nonce FROM schedule_wake WHERE singleton = 1").toArray()[0];
      if (prior && prior.revision >= body.revision) {
        check(prior.revision === body.revision && prior.nonce === body.nonce, "conflict", 409);
        return;
      }
      this.sql.exec(`INSERT OR REPLACE INTO schedule_wake
        (singleton, revision, nonce, due, attempts, sequence) VALUES (1, ?, ?, ?, 0, ?)`,
      body.revision, body.nonce, body.due, body.sequence);
    });
    await this.ensureAlarm();
    return this.snapshot(body);
  }

  async issue(body, route) {
    this.binding(body, `delegate_${route}`, issueFields);
    for (const name of ["boot", "task", "request", "job"]) decode(body[name], 16);
    for (const name of ["nonce", "epk", "fingerprint"]) decode(body[name], 32);
    taskTtl(body.ttl);
    integer(body.iat, 1, now() + 15);
    integer(body.accept_until, body.iat + 30, body.iat + 30);
    refs(body.refs);
    const permit = route === "permit_issue";
    check(useCase(body.use_case, body.refs, permit) === body.operation, "bad_scope", 403);
    const scope = JSON.stringify([body.use_case, body.refs.map(({ cat, ver }) => [cat, ver])]);
    const lease = this.ctx.storage.transactionSync(() => {
      const current = permit ? this.permit(body.grant) : this.current();
      const header = this.match(current, body);
      const iat = now();
      check(current.state !== "revoked", "authorization_revoked", 409);
      check(current.expires > iat, "authorization_expired", 409);
      check(body.accept_until > iat && body.iat + body.ttl > iat, "expired_request", 409);
      check(header.use_cases.includes(body.use_case) &&
        body.refs.every(({ cat, ver }) => header.refs.some((ref) => ref.cat === cat && ref.ver === ver)),
      "bad_scope", 403);
      if (permit) {
        check(body.grant === body.job && header.fingerprint === body.fingerprint &&
          canonicalizeRefs(body.refs) === canonicalizeRefs(header.refs), "bad_scope", 403);
        this.sql.exec("UPDATE permits SET used = 1 WHERE grant_id = ? AND state = 'active'", body.grant);
        return { current, header, iat, exp: Math.min(body.iat + body.ttl, iat + body.ttl, current.expires) };
      }
      const previous = this.sql.exec("SELECT * FROM admissions WHERE job = ?", body.job).toArray()[0];
      if (previous) {
        check(previous.fingerprint === body.fingerprint && previous.scope === scope &&
          !previous.finished, "conflict", 409);
      } else {
        check(route === "issue", "conflict", 409);
        check(current.task_limit === null || current.used < current.task_limit,
          "authorization_exhausted", 409);
        this.sql.exec("INSERT INTO admissions (job, fingerprint, scope) VALUES (?, ?, ?)",
          body.job, body.fingerprint, scope);
        this.sql.exec("UPDATE authorization SET used = used + 1 WHERE singleton = 1");
      }
      return { current, header, iat, exp: Math.min(body.iat + body.ttl, iat + body.ttl, current.expires) };
    });
    const boxed = JSON.parse(lease.current.envelope).body.box;
    const keys = await openPackage(this.env.RECIPIENT_PRIVATE, lease.header, boxed);
    const header = Object.fromEntries(oldFields.map((field) => [field, body[field]]));
    Object.assign(header, {
      type: "delegate_lease", request_digest: await digest(canonical(body)),
      grant: body.grant, sequence: body.sequence, epk: body.epk,
      lease: base64(crypto.getRandomValues(new Uint8Array(16))), iat: lease.iat, exp: lease.exp,
      parent_exp: lease.current.expires,
    });
    const selected = body.refs.map(({ cat, ver }) => keys.find((key) => key.cat === cat && key.ver === ver));
    const result = await this.signed({ ...header, box: await sealLease(body.epk, header, selected) });
    const current = permit ? this.permit(body.grant) : this.current();
    this.match(current, body);
    check(current.state === "active", "authorization_revoked", 409);
    check(lease.exp > now() && body.accept_until > now(), "expired_request", 409);
    if (permit) return result;
    const latest = this.sql.exec("SELECT finished FROM admissions WHERE job = ?", body.job).one();
    check(!latest.finished, "conflict", 409);
    return result;
  }

  async permitControl(body, route) {
    this.binding(body, `delegate_${route}`, [...common, "iat", "nonce"]);
    const time = now();
    integer(body.iat, Math.max(1, time - 30), time + 15);
    decode(body.nonce, 32);
    const current = this.permit(body.grant);
    this.match(current, body);
    if (route === "permit_finish") {
      this.sql.exec("UPDATE permits SET envelope = NULL, state = 'revoked' WHERE grant_id = ?", body.grant);
    }
    return this.snapshot(body, this.permit(body.grant));
  }

  async control(body, route) {
    const fields = route === "finish" ? ["job", "fingerprint"] : [];
    this.binding(body, `delegate_${route}`, [...common, "iat", "nonce", ...fields]);
    const time = now();
    integer(body.iat, Math.max(1, time - 30), time + 15);
    decode(body.nonce, 32);
    if (route === "finish") {
      decode(body.job, 16);
      decode(body.fingerprint, 32);
      this.match(this.current(), body);
      const admission = this.sql.exec("SELECT fingerprint FROM admissions WHERE job = ?", body.job).toArray()[0];
      check(admission?.fingerprint === body.fingerprint, "conflict", 409);
      this.sql.exec("UPDATE admissions SET finished = 1 WHERE job = ?", body.job);
    }
    if (route === "revoke") {
      this.ctx.storage.transactionSync(() => {
        const current = this.current();
        if (!current || current.sequence < body.sequence) {
          this.sql.exec("DELETE FROM admissions");
          this.sql.exec(`INSERT OR REPLACE INTO authorization
            (singleton, sequence, grant_id, expires, state) VALUES (1, ?, ?, 0, 'revoked')`,
          body.sequence, body.grant);
        } else {
          this.match(current, body);
          this.sql.exec("UPDATE authorization SET state = 'revoked', envelope = NULL WHERE singleton = 1");
        }
        this.sql.exec("DELETE FROM lifecycle");
        this.sql.exec("DELETE FROM schedule_wake");
        this.sql.exec("UPDATE permits SET envelope = NULL, state = 'revoked' WHERE state = 'active'");
      });
      await this.ensureAlarm();
    }
    return this.snapshot(body);
  }

  async alarm() {
    const current = this.current();
    const time = now();
    this.sql.exec("DELETE FROM permits WHERE expires <= ?", time);
    if (current?.state === "active" && current.expires <= time) {
      this.ctx.storage.transactionSync(() => {
        this.sql.exec(`UPDATE authorization SET state = 'expired', envelope = NULL
          WHERE singleton = 1 AND sequence = ? AND state = 'active'`, current.sequence);
        this.sql.exec("DELETE FROM admissions");
        this.sql.exec("DELETE FROM schedule_wake");
        if (this.installation.backend) {
          const body = JSON.parse(current.metadata);
          const fields = Object.fromEntries(common.map((name) => [name, body[name]]));
          const message = { ...fields, type: "delegate_expired", exp: current.expires };
          this.sql.exec("INSERT OR IGNORE INTO lifecycle (sequence, metadata, next_try) VALUES (?, ?, ?)",
            current.sequence, JSON.stringify(message), time);
        }
      });
    }
    const pending = this.sql.exec("SELECT * FROM lifecycle WHERE sequence = ?", current?.sequence ?? 0).toArray()[0];
    if (pending && pending.next_try <= time) {
      const next = time + Math.min(3600, 30 * 2 ** Math.min(pending.attempts, 7));
      this.sql.exec("UPDATE lifecycle SET attempts = attempts + 1, next_try = ? WHERE sequence = ?",
        next, pending.sequence);
      try {
        const origin = new URL(this.installation.backend);
        check(origin.protocol === "https:" && origin.origin === this.installation.backend);
        const body = await this.envelope(JSON.parse(pending.metadata));
        if (this.current()?.sequence !== pending.sequence || this.current().state !== "expired") return;
        const reply = await fetch(origin.origin + "/api/v1/vault/delegate/expiry", {
          method: "POST", redirect: "error", signal: AbortSignal.timeout(15000),
          headers: { "Content-Type": "application/json" }, body: canonical(body),
        });
        if (reply.status === 204 || reply.status === 410) {
          this.sql.exec("DELETE FROM lifecycle WHERE sequence = ?", pending.sequence);
        }
      } catch {
        // The signed event stays in the outbox while the backend is unreachable.
      }
    }
    const wake = this.sql.exec("SELECT * FROM schedule_wake WHERE singleton = 1").toArray()[0];
    if (wake?.due != null && wake.due <= time) {
      await this.sendWake(wake, time);
    }
    await this.ensureAlarm();
  }

  async sendWake(wake, time) {
    const current = this.current();
    if (current?.state !== "active" || current.sequence !== wake.sequence || current.expires <= time) return;
    const next = time + Math.min(1800, 30 * 2 ** Math.min(wake.attempts, 6));
    this.sql.exec("UPDATE schedule_wake SET due = ?, attempts = attempts + 1 WHERE revision = ?",
      next, wake.revision);
    if (!this.installation.backend) {
      this.sql.exec("UPDATE schedule_wake SET due = NULL WHERE revision = ?", wake.revision);
      return;
    }
    try {
      const origin = new URL(this.installation.backend);
      check(origin.protocol === "https:" && origin.origin === this.installation.backend);
      const header = JSON.parse(current.metadata);
      const fields = Object.fromEntries(common.map((name) => [name, header[name]]));
      const envelope = await this.envelope({
        ...fields, type: "delegate_wake", revision: wake.revision, nonce: wake.nonce,
      });
      const latest = this.current();
      if (latest?.sequence !== wake.sequence || latest.state !== "active" || latest.expires <= now()) return;
      const reply = await fetch(origin.origin + "/api/v1/vault/delegate/wake", {
        method: "POST", redirect: "error", signal: AbortSignal.timeout(15000),
        headers: { "Content-Type": "application/json" }, body: canonical(envelope),
      });
      if (reply.status === 204 || reply.status === 410) {
        this.sql.exec("UPDATE schedule_wake SET due = NULL WHERE revision = ?", wake.revision);
      }
    } catch {
      // Retry the same wake after a cold backend or transient network error.
    }
  }
}
