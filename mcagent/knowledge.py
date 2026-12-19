"""Local server knowledge: recipe snapshots, missing-material math and learned
experience states (G03 / G03a / G03b / U03).

Exact lookups and calculations never call a model. External lookup is opt-in,
version-scoped, sends only public query fields, caches results, and fails
closed to "cannot confirm" when offline.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable


class RecipeSyncError(ValueError):
    """Raised when a recipe snapshot fails validation; old snapshot is kept."""


@dataclass(frozen=True)
class MissingAnswer:
    required: dict[str, int]
    missing: dict[str, int]
    source: str
    version: str
    mc_version: str
    sync_status: str
    recipe: dict[str, Any]


@dataclass(frozen=True)
class ExternalResult:
    found: bool
    answer: str
    source: str = ""
    mc_version: str = ""
    from_cache: bool = False


@dataclass(frozen=True)
class ExperienceOutcome:
    ok: bool
    created: bool
    entry: dict[str, Any] = field(default_factory=dict)
    message: str = ""


def normalize_item(item: str) -> str:
    value = str(item or "").strip().lower()
    if value and ":" not in value:
        value = "minecraft:" + value
    return value


def validate_recipes(recipes: Any) -> list[dict[str, Any]]:
    if not isinstance(recipes, list) or not recipes:
        raise RecipeSyncError("配方快照必须是非空数组")
    cleaned: list[dict[str, Any]] = []
    for idx, recipe in enumerate(recipes):
        if not isinstance(recipe, dict):
            raise RecipeSyncError(f"配方 #{idx} 不是对象")
        result = normalize_item(recipe.get("result", ""))
        count = recipe.get("count", 1)
        if not result or not isinstance(count, int) or count <= 0:
            raise RecipeSyncError(f"配方 #{idx} 缺少合法产物或数量")
        ingredients = recipe.get("ingredients")
        if not isinstance(ingredients, list) or not ingredients:
            raise RecipeSyncError(f"配方 #{idx} 缺少材料列表")
        clean_ing: list[dict[str, Any]] = []
        for ing in ingredients:
            if not isinstance(ing, dict):
                raise RecipeSyncError(f"配方 #{idx} 材料格式错误")
            need = ing.get("count")
            if not isinstance(need, int) or need <= 0:
                raise RecipeSyncError(f"配方 #{idx} 材料数量非法")
            entry: dict[str, Any] = {"count": need}
            if ing.get("item"):
                entry["item"] = normalize_item(ing["item"])
            elif ing.get("tag"):
                entry["tag"] = str(ing["tag"])
                alts = ing.get("alternatives")
                if alts is not None:
                    if not isinstance(alts, list):
                        raise RecipeSyncError(f"配方 #{idx} 替代材料格式错误")
                    entry["alternatives"] = [normalize_item(a) for a in alts if str(a).strip()]
            else:
                raise RecipeSyncError(f"配方 #{idx} 材料缺少 item/tag")
            clean_ing.append(entry)
        cleaned.append({"result": result, "count": count, "ingredients": clean_ing})
    return cleaned


class KnowledgeService:
    def __init__(self, state, clock: Callable[[], float] = time.time):
        self.state = state
        self.clock = clock

    # ------------------------------------------------------------------ snapshots
    def sync_snapshot(self, server_id: str, version: str, mc_version: str, recipes: Any) -> str:
        """Stage, validate and atomically activate a new recipe snapshot."""

        now = self.clock()
        try:
            cleaned = validate_recipes(recipes)
            payload = json.dumps(cleaned, ensure_ascii=False)
        except RecipeSyncError as exc:
            with self.state.transaction() as conn:
                conn.execute(
                    "INSERT INTO snapshot(server_id, version, mc_version, status, payload, note, recorded_at) "
                    "VALUES (?, ?, ?, 'failed', '[]', ?, ?)",
                    (server_id, str(version), str(mc_version), str(exc)[:180], now),
                )
            raise
        with self.state.transaction() as conn:
            conn.execute("UPDATE snapshot SET status='staged' WHERE server_id=? AND status='active'", (server_id,))
            conn.execute(
                "INSERT INTO snapshot(server_id, version, mc_version, status, payload, note, recorded_at) "
                "VALUES (?, ?, ?, 'active', ?, '', ?)",
                (server_id, str(version), str(mc_version), payload, now),
            )
            conn.execute("DELETE FROM snapshot WHERE server_id=? AND status='staged' AND id NOT IN "
                         "(SELECT id FROM snapshot WHERE server_id=? AND status='active')", (server_id, server_id))
        return str(version)

    def _active(self, server_id: str):
        rows = self.state.query(
            "SELECT * FROM snapshot WHERE server_id=? AND status='active' ORDER BY id DESC LIMIT 1",
            (server_id,),
        )
        return rows[0] if rows else None

    def _sync_status(self, server_id: str, active) -> str:
        rows = self.state.query(
            "SELECT id FROM snapshot WHERE server_id=? AND status='failed' AND id > ? LIMIT 1",
            (server_id, active["id"]),
        )
        return "stale" if rows else "ok"

    def lookup(self, server_id: str, item: str) -> dict[str, Any] | None:
        row = self._active(server_id)
        if row is None:
            return None
        target = normalize_item(item)
        recipes = json.loads(row["payload"])
        for recipe in recipes:
            if recipe["result"] == target:
                return {
                    "result": recipe["result"],
                    "count": recipe["count"],
                    "ingredients": recipe["ingredients"],
                    "source": "local_snapshot",
                    "version": row["version"],
                    "mc_version": row["mc_version"],
                    "recorded_at": row["recorded_at"],
                    "sync_status": self._sync_status(server_id, row),
                }
        return None

    def reverse_lookup(self, server_id: str, ingredient: str) -> list[dict[str, Any]]:
        row = self._active(server_id)
        if row is None:
            return []
        target = normalize_item(ingredient)
        out = []
        for recipe in json.loads(row["payload"]):
            for ing in recipe["ingredients"]:
                if ing.get("item") == target:
                    out.append(recipe)
                    break
        return out

    def missing_for(
        self,
        server_id: str,
        item: str,
        *,
        batches: int,
        per_batch: int,
        inventory: dict[str, int],
    ) -> MissingAnswer | None:
        recipe = self.lookup(server_id, item)
        if recipe is None:
            return None
        if batches < 0 or per_batch < 0:
            raise ValueError("批次和数量不能为负")
        crafts = batches * per_batch
        stock = {normalize_item(k): int(v) for k, v in (inventory or {}).items()}
        required: dict[str, int] = {}
        missing: dict[str, int] = {}
        for ing in recipe["ingredients"]:
            need = ing["count"] * crafts
            if ing.get("item"):
                key = ing["item"]
                have = stock.get(key, 0)
                required[key] = required.get(key, 0) + need
            else:
                key = ing.get("tag", "tag")
                alts = ing.get("alternatives") or []
                have = sum(stock.get(a, 0) for a in alts) if alts else 0
                required[key] = required.get(key, 0) + need
            missing[key] = max(0, required[key] - have)
        return MissingAnswer(
            required=required,
            missing=missing,
            source="local_snapshot",
            version=recipe["version"],
            mc_version=recipe["mc_version"],
            sync_status=recipe["sync_status"],
            recipe=recipe,
        )

    # ------------------------------------------------------------------ experience
    def submit_experience(
        self,
        answer: str,
        *,
        version: str,
        source: str = "player",
        status: str = "pending",
        evidence: str = "",
        module: str = "",
        question: str = "",
        visibility: str = "public",
    ) -> ExperienceOutcome:
        text = str(answer or "").strip()
        if not text:
            return ExperienceOutcome(False, False, {}, "内容为空")
        ver = str(version or "").strip()
        if not ver:
            return ExperienceOutcome(False, False, {}, "缺少适用版本")
        # player/unknown sources can never self-verify
        trusted = source in {"owner", "admin"}
        final_status = "verified" if (status == "verified" and trusted) else "pending"
        now = self.clock()
        with self.state.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM experience WHERE module=? AND question=? AND answer=? AND version=? LIMIT 1",
                (module, question, text, ver),
            ).fetchone()
            if existing is not None:
                return ExperienceOutcome(True, False, dict(existing), "已存在相同条目")
            cur = conn.execute(
                """
                INSERT INTO experience(module, question, answer, version, source, status, visibility,
                                       evidence, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (module, question, text, ver, source, final_status, visibility, evidence, now, now),
            )
            row_id = cur.lastrowid
            row = conn.execute("SELECT * FROM experience WHERE id=?", (row_id,)).fetchone()
            return ExperienceOutcome(True, True, dict(row))

    def experiences(self, module: str, *, version: str | None = None, confirmed_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM experience WHERE module=?"
        params: list[Any] = [module]
        if version is not None:
            sql += " AND version=?"
            params.append(version)
        if confirmed_only:
            sql += " AND status='verified'"
        rows = self.state.query(sql + " ORDER BY id", tuple(params))
        return [dict(r) for r in rows]

    def confirmed_answer(self, module: str, question: str, *, version: str) -> dict[str, Any] | None:
        rows = self.state.query(
            "SELECT * FROM experience WHERE module=? AND question=? AND version=? "
            "AND status='verified' AND visibility='public' ORDER BY id DESC LIMIT 1",
            (module, question, version),
        )
        return dict(rows[0]) if rows else None

    def invalidate_for_version(self, module: str, new_version: str) -> int:
        now = self.clock()
        with self.state.transaction() as conn:
            cur = conn.execute(
                "UPDATE experience SET status='needs_review', updated_at=? "
                "WHERE module=? AND status='verified' AND version != ?",
                (now, module, str(new_version)),
            )
            return int(cur.rowcount)


class ExternalLookup:
    """Opt-in public lookup with strict public query fields and caching."""

    def __init__(
        self,
        kb: KnowledgeService,
        fetcher: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        allowed_versions: set[str] | None = None,
        enabled: bool = True,
    ):
        self.kb = kb
        self.fetcher = fetcher
        self.allowed_versions = set(allowed_versions or set())
        self.enabled = enabled
        self._cache: dict[tuple[str, str, tuple[str, ...]], ExternalResult] = {}

    def lookup(self, *, mod: str, version: str, keywords: list[str]) -> ExternalResult:
        if not self.enabled:
            return ExternalResult(False, "无法确认：外部资料补充已关闭")
        ver = str(version or "").strip()
        if self.allowed_versions and ver not in self.allowed_versions:
            return ExternalResult(False, "无法确认：版本不在允许范围内")
        # only public query fields leave the process
        query = {
            "mod": str(mod or "").strip(),
            "version": ver,
            "keywords": [str(k).strip() for k in keywords if str(k).strip()],
        }
        key = (query["mod"], ver, tuple(query["keywords"]))
        cached = self._cache.get(key)
        if cached is not None:
            return ExternalResult(cached.found, cached.answer, cached.source, cached.mc_version, True)
        try:
            raw = self.fetcher(query)
        except Exception:  # noqa: BLE001
            result = ExternalResult(False, "无法确认：断网且本地没有依据")
            self._cache[key] = result
            return result
        if not isinstance(raw, dict) or not raw.get("answer") or not raw.get("source"):
            result = ExternalResult(False, "无法确认：没有可核查出处的资料")
            self._cache[key] = result
            return result
        result = ExternalResult(
            True,
            str(raw["answer"]),
            str(raw["source"]),
            str(raw.get("mc_version", ver)),
            False,
        )
        self._cache[key] = result
        return result
