"""An owner-signed manifest and a fenced, atomic rotation of one category."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from time import monotonic
from typing import Any

from ..authz.audit import verify_entries
from ..memory.storage import SEALED_COLUMNS, STORAGE_CATEGORIES, ScopedStore
from .errors import VaultProtocolError
from .pairing import pins_of, verified_manifest
from .schema import b64u_decode, b64u_encode, canonical_bytes
from .scope import KeyScope, ReservedWrites
from .signing import verify_es256
from .storage_layout import SPECS, TableSpec, _decode, _quoted
from .store import ServingBoot, VaultStore

_BATCH_ROWS = 64
_BATCH_SECONDS = 20


@dataclass(frozen=True)
class Rotation:
    snapshot: Any
    manifest: dict
    category: str
    old: int
    new: int
    digest: bytes

    @classmethod
    def verify(cls, snapshot, envelope: Any) -> Rotation:
        current = verified_manifest(snapshot)
        pins = pins_of(snapshot)
        body = verify_es256(
            envelope,
            pinned_public=b64u_decode(pins["phone_pub"], field="phone_pub"),
            expected_type="manifest",
        )
        if (
            body["vault"] != current["vault"]
            or body["device"] != current["device"]
            or body["epoch"] != snapshot["epoch"]
            or body["revision"] != current["revision"] + 1
            or body["previous_digest"] != b64u_encode(snapshot["digest"])
        ):
            raise VaultProtocolError("stale_manifest")
        if any(
            body.get(field) != current.get(field)
            for field in ("recovery_public", "recovery_verify", "historical_lookups")
        ):
            raise VaultProtocolError("bad_field")
        before = {(entry["cat"], entry["ver"]): entry for entry in current["entries"]}
        after = {(entry["cat"], entry["ver"]): entry for entry in body["entries"]}
        if not before.keys() < after.keys() or len(after) != len(before) + 1:
            raise VaultProtocolError("bad_field")
        cat, new = next(iter(after.keys() - before.keys()))
        old = next(
            ver
            for (category, ver), entry in before.items()
            if category == cat and entry["status"] == "active"
        )
        if new != max(ver for category, ver in before if category == cat) + 1:
            raise VaultProtocolError("bad_field")
        if after[cat, new]["status"] != "active":
            raise VaultProtocolError("bad_field")
        for ref, entry in before.items():
            expected = {**entry, "status": "read_only"} if ref == (cat, old) else entry
            if after[ref] != expected:
                raise VaultProtocolError("bad_field")
        ingress = body["ingress_public"]
        if cat == "ingress":
            if ingress[:-1] != current["ingress_public"] or any(
                item["public"] == ingress[-1]["public"] for item in ingress[:-1]
            ):
                raise VaultProtocolError("bad_field")
        elif ingress != current["ingress_public"]:
            raise VaultProtocolError("bad_field")
        return cls(snapshot, envelope, cat, old, new, sha256(canonical_bytes(body)).digest())

    @property
    def vault(self) -> bytes:
        return self.snapshot["vault_id"]

    async def _freeze(self, conn) -> bool:
        return bool(
            await conn.fetchval(
                "SELECT 1 FROM vault_state WHERE vault_id = $1 AND epoch = $2 AND generation = $3"
                " AND digest = $4 AND state IN ('locked', 'available') FOR NO KEY UPDATE",
                self.vault,
                self.snapshot["epoch"],
                self.snapshot["generation"],
                self.snapshot["digest"],
            )
        )

    async def stage(self, store: VaultStore, boot: ServingBoot) -> None:
        async with store._mutation(boot) as conn:
            if not await self._freeze(conn):
                raise VaultProtocolError("stale_generation")
            if not await conn.fetchval(
                "INSERT INTO vault_rotation (vault_id, base_digest, digest, epoch, category, state)"
                " VALUES ($1, $2, $3, $4, $5, 'prepared') ON CONFLICT (vault_id) DO UPDATE"
                " SET base_digest = EXCLUDED.base_digest, digest = EXCLUDED.digest,"
                " epoch = EXCLUDED.epoch, category = EXCLUDED.category, state = 'prepared'"
                " WHERE vault_rotation.state = 'committed' OR vault_rotation.epoch <> EXCLUDED.epoch"
                " OR vault_rotation.base_digest <> EXCLUDED.base_digest"
                " OR vault_rotation.digest = EXCLUDED.digest RETURNING true",
                self.vault,
                self.snapshot["digest"],
                self.digest,
                self.snapshot["epoch"],
                self.category,
            ):
                raise VaultProtocolError("conflict")
            await conn.execute(
                "DELETE FROM vault_rotation_shadow WHERE vault_id = $1 AND digest <> $2",
                self.vault,
                self.digest,
            )

    async def commit(
        self,
        store: VaultStore,
        boot: ServingBoot,
        scope: KeyScope | None = None,
        authorize: Callable[[ReservedWrites | None], Awaitable[KeyScope]] | None = None,
        guard: Callable[[], None] | None = None,
    ) -> bool:
        async with store._mutation(boot, check=guard) as conn:
            if self.category == "ingress":
                await store.lock_ingress_admission(conn)
            if not await self._freeze(conn):
                return False
            ready = await conn.fetchval(
                "SELECT 1 FROM vault_rotation WHERE vault_id = $1 AND digest = $2 AND state = 'prepared'",
                self.vault,
                self.digest,
            )
            if not ready:
                raise VaultProtocolError("conflict")
            if self.category == "ingress":
                await conn.execute("LOCK TABLE vault_ingress_queue IN SHARE ROW EXCLUSIVE MODE")
                if await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM vault_ingress_queue WHERE vault_id = $1)",
                    self.vault,
                ):
                    raise VaultProtocolError("conflict")
                if authorize is None:
                    raise VaultProtocolError("unauthorized")
                with await authorize(None) as granted:
                    granted.require("ingress", self.old)
                    granted.require("ingress", self.new)
            else:
                if authorize is not None:
                    tables = await self._inventory(conn)
                    max_columns = max((len(spec.columns) for spec in tables), default=1)
                    writes = await store.reserve_aead(
                        vault_id=self.vault,
                        cat=self.category,
                        ver=self.new,
                        count=max(1, _BATCH_ROWS * max_columns),
                    )
                    with await authorize(writes) as granted:
                        if not await self.rewrite(conn, granted, tables):
                            return True
                elif scope is not None:
                    if not await self.rewrite(conn, scope):
                        return True
                else:
                    raise VaultProtocolError("unauthorized")
            revision = self.snapshot["revision"] + 1
            encoded = canonical_bytes(self.manifest)
            await conn.execute(
                "INSERT INTO vault_manifest (vault_id, revision, digest, previous_digest, manifest)"
                " VALUES ($1, $2, $3, $4, $5)",
                self.vault,
                revision,
                self.digest,
                self.snapshot["digest"],
                encoded,
            )
            await conn.execute(
                "UPDATE vault_state SET revision = $2, digest = $3, manifest = $4,"
                " generation = generation + 1, updated_at = now() WHERE vault_id = $1",
                self.vault,
                revision,
                self.digest,
                encoded,
            )
            await conn.execute(
                "DELETE FROM vault_rotation_shadow WHERE vault_id = $1",
                self.vault,
            )
            await conn.execute(
                "UPDATE vault_rotation SET state = 'committed' WHERE vault_id = $1",
                self.vault,
            )
        boot.authorization_revision += 1
        return True

    async def _inventory(self, conn) -> list[TableSpec]:
        specs = [
            spec for spec in SPECS.values() if STORAGE_CATEGORIES.get(spec.table) == self.category
        ]
        for spec in specs:
            if {column.column for column in spec.columns} != SEALED_COLUMNS.get(spec.table, set()):
                raise VaultProtocolError("category_unavailable")
        expected = {table for table, cat in STORAGE_CATEGORIES.items() if cat == self.category}
        if expected - {"audit_log"} != {spec.table for spec in specs}:
            raise VaultProtocolError("category_unavailable")
        tables = [spec.table for spec in specs]
        if self.category == "memory":
            tables.append("forgotten_events")
        if self.category == "operations":
            tables.append("audit_log")
        identifiers = ", ".join(_quoted(name) for name in sorted(tables))
        await conn.execute(f"LOCK TABLE {identifiers} IN SHARE ROW EXCLUSIVE MODE")
        return specs

    async def rewrite(self, conn, scope: KeyScope, tables: list[TableSpec] | None = None) -> bool:
        if scope.operation != "maintenance" or scope.vault_id != self.vault:
            raise VaultProtocolError("bad_scope")
        if any(cat != self.category for cat, _ in scope.refs):
            raise VaultProtocolError("bad_scope")
        scope.require(self.category, self.old)
        scope.require(self.category, self.new)
        if tables is None:
            tables = await self._inventory(conn)
        old = ScopedStore(scope, cat=self.category, ver=self.old)
        new = ScopedStore(scope, cat=self.category, ver=self.new)
        layouts = [(spec, await self._columns(conn, spec)) for spec in tables]
        remaining = _BATCH_ROWS
        deadline = monotonic() + _BATCH_SECONDS
        for spec, columns in layouts:
            if not columns:
                continue
            table = _quoted(spec.table)
            row_digest, source_digest = _fingerprints(spec)
            rows = conn.cursor(
                f"SELECT t.*, {row_digest} AS row_digest, {source_digest} AS source_digest"
                f" FROM {table} t WHERE NOT EXISTS ("  # noqa: S608
                " SELECT 1 FROM vault_rotation_shadow s WHERE s.vault_id = $1 AND s.digest = $2"
                " AND s.table_name = $3 AND s.row_digest = "
                f"{row_digest} AND s.source_digest = {source_digest}) LIMIT $4",
                self.vault,
                self.digest,
                spec.table,
                remaining + 1,
                prefetch=1,
            )
            async for row in rows:
                if remaining == 0:
                    return False
                values = self._transform(spec, scope, old, new, row, columns)
                await conn.execute(
                    "INSERT INTO vault_rotation_shadow"
                    " (vault_id, digest, table_name, row_digest, source_digest, payload_enc)"
                    " VALUES ($1, $2, $3, $4, $5, $6)"
                    " ON CONFLICT (vault_id, digest, table_name, row_digest) DO UPDATE"
                    " SET source_digest = EXCLUDED.source_digest, payload_enc = EXCLUDED.payload_enc",
                    self.vault,
                    self.digest,
                    spec.table,
                    row["row_digest"],
                    row["source_digest"],
                    canonical_bytes(
                        {
                            name: "\\x" + value.hex() if isinstance(value, bytes) else value
                            for name, value in values.items()
                        }
                    ),
                )
                remaining -= 1
                if monotonic() >= deadline:
                    return False
        if self.category == "operations":
            audit = await conn.fetch("SELECT * FROM audit_log ORDER BY seq")
            if not verify_entries(audit).ok:
                raise VaultProtocolError("category_unavailable")
        await self._retain_opaque(conn)
        for spec, columns in layouts:
            if columns:
                await self._apply_shadow(conn, spec, columns)
        scope.require(self.category, self.new)
        return True

    async def _retain_opaque(self, conn) -> None:
        if self.category == "memory":
            rows = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM forgotten_events)")
            domain = "event.dedup"
        elif self.category == "operations":
            rows = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM processed_updates WHERE dedup_token IS NOT NULL AND identity_enc IS NULL)"
            )
            domain = "processed.update"
        else:
            return
        if rows:
            await conn.execute(
                "INSERT INTO vault_rotation_lookup (vault_id, domain, version) VALUES ($1, $2, $3)"
                " ON CONFLICT DO NOTHING",
                self.vault,
                domain,
                self.old,
            )

    async def _columns(self, conn, spec):
        metadata = await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'"
            " AND table_name = $1 AND column_name IN ('key_version', 'key_id')",
            spec.table,
        )
        return list(
            dict.fromkeys(
                [
                    *(column.column for column in spec.columns),
                    *(token.column for token in spec.tokens),
                    *(row["column_name"] for row in metadata),
                ]
            )
        )

    async def _apply_shadow(self, conn, spec: TableSpec, columns: list[str]) -> None:
        table = _quoted(spec.table)
        row_digest, source_digest = _fingerprints(spec)
        updates = ", ".join(f"{_quoted(name)} = p.{_quoted(name)}" for name in columns)
        result = await conn.execute(
            f"UPDATE {table} t SET {updates} FROM vault_rotation_shadow s"  # noqa: S608
            f" CROSS JOIN LATERAL jsonb_populate_record(NULL::{table}, convert_from(s.payload_enc, 'UTF8')::jsonb) p"
            " WHERE s.vault_id = $1 AND s.digest = $2 AND s.table_name = $3"
            f" AND s.row_digest = {row_digest} AND s.source_digest = {source_digest}",
            self.vault,
            self.digest,
            spec.table,
        )
        if result != f"UPDATE {await _count(conn, spec.table)}":
            raise VaultProtocolError("conflict")

    def _transform(self, spec, scope, old, new, row, columns):
        keys = (spec.pk, *spec.extra_keys)
        originals = tuple(row[name] for name in keys)
        row_id = _row_id(originals)
        raw = {
            column.column: old.unseal_bytes(
                row[column.column], table=spec.table, column=column.column, row_id=row_id
            )
            for column in spec.columns
            if row[column.column] is not None
        }
        tokens = {}
        plains = (
            {
                column.column: _decode(raw[column.column], column.codec)
                for column in spec.columns
                if column.column in raw
            }
            if spec.tokens
            else {}
        )
        for token in spec.tokens:
            if row[token.column] is None:
                tokens[token.column] = None
                continue
            if spec.table == "processed_updates" and "identity_enc" not in plains:
                tokens[token.column] = row[token.column]
                continue
            try:
                value = token.derive(plains, row)
                compute = scope.dedup if token.dedup else scope.token
                if compute(token.domain, value, version=self.old) != row[token.column]:
                    raise VaultProtocolError("category_unavailable")
                tokens[token.column] = compute(token.domain, value, version=self.new)
            except (AttributeError, KeyError, TypeError, ValueError):
                raise VaultProtocolError("category_unavailable") from None
        target_id = _row_id(tuple(tokens.get(name, row[name]) for name in keys))
        boxes = {}
        for column in spec.columns:
            name = column.column
            box = None
            if name in raw:
                box = new.seal_bytes(raw[name], table=spec.table, column=name, row_id=target_id)
                if (
                    new.unseal_bytes(box, table=spec.table, column=name, row_id=target_id)
                    != raw[name]
                ):
                    raise VaultProtocolError("category_unavailable")
            boxes[name] = box
        return {name: (boxes | tokens).get(name, f"v{self.new}") for name in columns}


def _fingerprints(spec: TableSpec) -> tuple[str, str]:
    key = ", ".join(f"t.{_quoted(name)}" for name in (spec.pk, *spec.extra_keys))
    return (
        f"sha256(convert_to(jsonb_build_array({key})::text, 'UTF8'))",
        "sha256(convert_to(to_jsonb(t)::text, 'UTF8'))",
    )


def _row_id(keys: tuple) -> str:
    if len(keys) > 1:
        return sha256("\x1f".join(keys).encode()).hexdigest()
    value = keys[0]
    return value.hex() if isinstance(value, bytes) else str(value)


async def _count(conn, table: str) -> int:
    return await conn.fetchval(f"SELECT count(*) FROM {_quoted(table)}")  # noqa: S608
