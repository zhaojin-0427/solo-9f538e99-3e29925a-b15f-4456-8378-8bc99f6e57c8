"""样书补印 API。

印厂用手头的单面印张和少量空白纸配齐一册样书：

- 开批：登记至多 24 帖的正反面版号、至多 48 张纸的纸号与已印版号（空白纸留空），
  全册配得齐才开批，否则拒批；
- 领纸：工人为书帖报纸号。已印版号对上哪一面就补印另一面，空白纸两面都印。
  纸张合用、且领走后余纸仍能给未领的书帖各配一张，才发补印指令；
- 同批并发领纸：一帖只发一张，一张纸只发给一帖；同帖同纸重试返回原指令；
  领纸失败不占纸；
- 机上排班：机长按批报机上当前版号和请求号领下一趟。只安排已领纸上尚未确认
  印完的面（待印版号至多 6 个），一趟一块版，空白纸等正面确认后才安排反面；
  从当前版号按最少换版方案发第一趟，同批至多一趟待确认，同请求号重领回原单，
  凭单号确认印完且重复确认只记一次；
- 指令与趟单存 SQLite，可按批查询；重启后已签发的单仍可确认。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager

from fastapi import FastAPI, HTTPException

from . import db
from .core import Sheet, Signature, feasible, prints_for
from .schemas import (
    BatchCreate,
    BatchOut,
    ClaimIn,
    InstructionOut,
    PrintJob,
    RunConfirmOut,
    RunFace,
    RunIn,
    RunOut,
)
from .scheduling import (
    BACK,
    FRONT,
    MAX_PENDING_PLATES,
    PendingFace,
    distinct_plates,
    plan_runs,
)

DEFAULT_DB_PATH = os.environ.get("REPRINT_DB", "reprint.db")

# 测试钩子：排班取写锁前等待，模拟“算单期间有新领纸/完工”的并发交错。
# 生产环境为 0；测试里可 monkeypatch 该属性。PLANNING_HOOK 在睡眠前触发，
# 供测试线程对齐“算单进行中”的时刻。
PLANNING_DELAY_SECONDS = 0.0
PLANNING_HOOK = None


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError:
        pass  # 事务已提交或已回滚


def _instruction_from_row(row: sqlite3.Row, replayed: bool) -> InstructionOut:
    return InstructionOut(
        batch_id=row["batch_id"],
        signature_no=row["signature_no"],
        sheet_no=row["sheet_no"],
        prints=[PrintJob(**p) for p in json.loads(row["prints"])],
        replayed=replayed,
    )


def _gather_pending_faces(conn: sqlite3.Connection, batch_id: int) -> list[PendingFace]:
    """汇总该批已领纸上所有尚未确认印完的面。

    - 补印指令（instructions）给出每张已领纸的待印面；
    - 趟单（print_runs）里已确认的面从待印集合中扣除；
    - 原为空白的纸（指令含正、反两个面）标记 blank_origin，其反面受
      “正面确认印完后才可安排”约束。
    """
    instructions = conn.execute(
        "SELECT signature_no, sheet_no, prints FROM instructions WHERE batch_id = ?",
        (batch_id,),
    ).fetchall()
    done_rows = conn.execute(
        "SELECT faces FROM print_runs WHERE batch_id = ? AND status = 'confirmed'",
        (batch_id,),
    ).fetchall()
    confirmed_faces: set[tuple[str, str]] = set()
    for r in done_rows:
        for face in json.loads(r["faces"]):
            confirmed_faces.add((face["sheet_no"], face["side"]))

    pending: list[PendingFace] = []
    for instr in instructions:
        prints = json.loads(instr["prints"])
        blank_origin = len(prints) == 2
        for p in prints:
            if (instr["sheet_no"], p["side"]) in confirmed_faces:
                continue
            pending.append(
                PendingFace(
                    sheet_no=instr["sheet_no"],
                    signature_no=instr["signature_no"],
                    side=p["side"],
                    plate=p["plate"],
                    blank_origin=blank_origin,
                )
            )
    return pending


def _run_from_row(row: sqlite3.Row, replayed: bool) -> RunOut:
    faces = [RunFace(**f) for f in json.loads(row["faces"])]
    sheet_nos = {f.sheet_no for f in faces}
    return RunOut(
        run_id=row["id"],
        batch_id=row["batch_id"],
        request_no=row["request_no"],
        sheet_no=next(iter(sheet_nos)) if len(sheet_nos) == 1 else None,
        faces=faces,
        plate=row["plate"],
        press_plate=row["press_plate"],
        total_plate_changes=row["total_plate_changes"],
        status=row["status"],
        replayed=replayed,
        created_at=row["created_at"],
        confirmed_at=row["confirmed_at"],
    )


def _claim_locked(
    conn: sqlite3.Connection, batch_id: int, signature_no: str, sheet_no: str
) -> InstructionOut:
    """在已持有写锁（BEGIN IMMEDIATE）的连接上处理一次领纸。"""
    if conn.execute("SELECT 1 FROM batches WHERE id = ?", (batch_id,)).fetchone() is None:
        raise HTTPException(404, f"批 {batch_id} 不存在")
    sig_row = conn.execute(
        "SELECT * FROM signatures WHERE batch_id = ? AND signature_no = ?",
        (batch_id, signature_no),
    ).fetchone()
    if sig_row is None:
        raise HTTPException(404, f"批 {batch_id} 中没有帖 {signature_no}")
    sheet_row = conn.execute(
        "SELECT * FROM sheets WHERE batch_id = ? AND sheet_no = ?",
        (batch_id, sheet_no),
    ).fetchone()
    if sheet_row is None:
        raise HTTPException(404, f"批 {batch_id} 中没有纸 {sheet_no}")

    # 同帖同纸重试：返回原指令；同帖换纸：一帖只发一张，拒发
    existing = conn.execute(
        "SELECT * FROM instructions WHERE batch_id = ? AND signature_no = ?",
        (batch_id, signature_no),
    ).fetchone()
    if existing is not None:
        if existing["sheet_no"] == sheet_no:
            return _instruction_from_row(existing, replayed=True)
        raise HTTPException(409, f"帖 {signature_no} 已领纸 {existing['sheet_no']}，一帖只发一张")

    # 一张纸只发给一帖
    taken = conn.execute(
        "SELECT signature_no FROM instructions WHERE batch_id = ? AND sheet_no = ?",
        (batch_id, sheet_no),
    ).fetchone()
    if taken is not None:
        raise HTTPException(409, f"纸 {sheet_no} 已发给帖 {taken['signature_no']}，一张纸只发给一帖")

    # 纸张合用：已印版号对上哪一面就补印另一面，空白纸两面都印
    sig = Signature(sig_row["signature_no"], sig_row["front_plate"], sig_row["back_plate"])
    sheet = Sheet(sheet_row["sheet_no"], sheet_row["printed_plate"])
    prints = prints_for(sig, sheet)
    if prints is None:
        raise HTTPException(
            409,
            f"纸 {sheet_no} 的已印版号「{sheet_row['printed_plate']}」与帖 {signature_no} "
            "的正反面版号都对不上，纸张不合用",
        )

    # 余纸还能给未领的书帖各配一张，才发指令
    claimed = conn.execute(
        "SELECT signature_no, sheet_no FROM instructions WHERE batch_id = ?", (batch_id,)
    ).fetchall()
    claimed_sigs = {r["signature_no"] for r in claimed} | {signature_no}
    claimed_sheets = {r["sheet_no"] for r in claimed} | {sheet_no}
    rest_sigs = [
        Signature(r["signature_no"], r["front_plate"], r["back_plate"])
        for r in conn.execute(
            "SELECT * FROM signatures WHERE batch_id = ?", (batch_id,)
        ).fetchall()
        if r["signature_no"] not in claimed_sigs
    ]
    rest_sheets = [
        Sheet(r["sheet_no"], r["printed_plate"])
        for r in conn.execute("SELECT * FROM sheets WHERE batch_id = ?", (batch_id,)).fetchall()
        if r["sheet_no"] not in claimed_sheets
    ]
    if not feasible(rest_sigs, rest_sheets):
        raise HTTPException(409, "领走此纸后，余纸不够给未领的书帖各配一张，不予发放")

    cur = conn.execute(
        "INSERT INTO instructions (batch_id, signature_no, sheet_no, prints) VALUES (?, ?, ?, ?)",
        (batch_id, signature_no, sheet_no, json.dumps(prints, ensure_ascii=False)),
    )
    row = conn.execute("SELECT * FROM instructions WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _instruction_from_row(row, replayed=False)


def _issue_run_locked(
    conn: sqlite3.Connection, batch_id: int, request_no: str, current_plate: str
) -> RunOut:
    """在已持有写锁的连接上签发下一趟补印单（或重放原单）。"""
    if conn.execute("SELECT 1 FROM batches WHERE id = ?", (batch_id,)).fetchone() is None:
        raise HTTPException(404, f"批 {batch_id} 不存在")

    # 同一请求号重领：取回原单（无论原单待确认还是已确认）
    existing = conn.execute(
        "SELECT * FROM print_runs WHERE batch_id = ? AND request_no = ?",
        (batch_id, request_no),
    ).fetchone()
    if existing is not None:
        return _run_from_row(existing, replayed=True)

    # 每批最多一趟待确认
    pending = conn.execute(
        "SELECT id FROM print_runs WHERE batch_id = ? AND status = 'pending'",
        (batch_id,),
    ).fetchone()
    if pending is not None:
        raise HTTPException(409, f"批 {batch_id} 已有待确认趟单 {pending['id']}，先确认再领下一趟")

    pending_faces = _gather_pending_faces(conn, batch_id)
    if not pending_faces:
        raise HTTPException(409, "已领纸上没有待印面，无可排班")

    # 待印版号（含被正面挡住的反面）至多 6 个
    plates = distinct_plates(pending_faces)
    if len(plates) > MAX_PENDING_PLATES:
        raise HTTPException(
            409,
            f"待印版号 {len(plates)} 个（{', '.join(plates)}），超过上限 "
            f"{MAX_PENDING_PLATES} 个，请先确认部分趟单后再领",
        )

    total_changes, runs = plan_runs(pending_faces, current_plate)
    first = runs[0]
    cur = conn.execute(
        """
        INSERT INTO print_runs
            (batch_id, request_no, plate, press_plate, faces, total_plate_changes, status)
        VALUES (?, ?, ?, ?, ?, ?, 'pending')
        """,
        (
            batch_id,
            request_no,
            first.plate,
            current_plate,
            json.dumps([f.__dict__ for f in first.faces], ensure_ascii=False),
            total_changes,
        ),
    )
    row = conn.execute("SELECT * FROM print_runs WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _run_from_row(row, replayed=False)


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DEFAULT_DB_PATH
    db.init_db(path)

    app = FastAPI(
        title="样书补印 API",
        version="1.1.0",
        description=(
            "单面印张加空白纸配齐一册样书：开批、领纸、补印指令管理，"
            "以及机上按最少换版签发/确认补印趟单。"
        ),
    )

    @contextmanager
    def session():
        """在端点所在线程内创建并关闭连接（sqlite3 连接不能跨线程使用）。"""
        conn = db.connect(path)
        try:
            yield conn
        finally:
            conn.close()

    @app.post("/batches", response_model=BatchOut, status_code=201, summary="开批")
    def create_batch(payload: BatchCreate):
        """登记书帖与纸张并开批。全册配得齐才开批，否则返回 409 且不落库。"""
        sig_nos = [s.signature_no for s in payload.signatures]
        sheet_nos = [s.sheet_no for s in payload.sheets]
        if len(set(sig_nos)) != len(sig_nos):
            raise HTTPException(422, "帖号重复")
        if len(set(sheet_nos)) != len(sheet_nos):
            raise HTTPException(422, "纸号重复")

        signatures = [
            Signature(s.signature_no, s.front_plate, s.back_plate) for s in payload.signatures
        ]
        sheets = [Sheet(s.sheet_no, s.printed_plate) for s in payload.sheets]
        if not feasible(signatures, sheets):
            raise HTTPException(409, "全册配不齐：现有纸张无法给每帖各配一张合用纸张，不予开批")

        with session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                batch_id = conn.execute("INSERT INTO batches DEFAULT VALUES").lastrowid
                conn.executemany(
                    "INSERT INTO signatures (batch_id, signature_no, front_plate, back_plate) "
                    "VALUES (?, ?, ?, ?)",
                    [(batch_id, s.signature_no, s.front_plate, s.back_plate) for s in signatures],
                )
                conn.executemany(
                    "INSERT INTO sheets (batch_id, sheet_no, printed_plate) VALUES (?, ?, ?)",
                    [(batch_id, s.sheet_no, s.printed_plate) for s in sheets],
                )
                conn.execute("COMMIT")
            except Exception:
                _rollback(conn)
                raise
            created_at = conn.execute(
                "SELECT created_at FROM batches WHERE id = ?", (batch_id,)
            ).fetchone()["created_at"]
        return BatchOut(
            batch_id=batch_id,
            created_at=created_at,
            signature_count=len(signatures),
            sheet_count=len(sheets),
        )

    @app.get("/batches/{batch_id}", summary="批次详情")
    def get_batch(batch_id: int):
        with session() as conn:
            batch = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if batch is None:
                raise HTTPException(404, f"批 {batch_id} 不存在")
            sigs = conn.execute(
                """
                SELECT s.signature_no, s.front_plate, s.back_plate, i.sheet_no AS claimed_sheet
                FROM signatures s
                LEFT JOIN instructions i
                  ON i.batch_id = s.batch_id AND i.signature_no = s.signature_no
                WHERE s.batch_id = ? ORDER BY s.signature_no
                """,
                (batch_id,),
            ).fetchall()
            sheets = conn.execute(
                """
                SELECT sh.sheet_no, sh.printed_plate, i.signature_no AS claimed_by
                FROM sheets sh
                LEFT JOIN instructions i
                  ON i.batch_id = sh.batch_id AND i.sheet_no = sh.sheet_no
                WHERE sh.batch_id = ? ORDER BY sh.sheet_no
                """,
                (batch_id,),
            ).fetchall()
        return {
            "batch_id": batch_id,
            "created_at": batch["created_at"],
            "complete": all(r["claimed_sheet"] for r in sigs),
            "signatures": [dict(r) for r in sigs],
            "sheets": [dict(r) for r in sheets],
        }

    @app.post(
        "/batches/{batch_id}/claims", response_model=InstructionOut, summary="领纸（发补印指令）"
    )
    def claim(batch_id: int, payload: ClaimIn):
        """工人为书帖报纸号领纸。规则见模块 docstring；失败不占纸。"""
        with session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = _claim_locked(conn, batch_id, payload.signature_no, payload.sheet_no)
                conn.execute("COMMIT")
                return result
            except Exception:
                _rollback(conn)
                raise

    @app.get("/batches/{batch_id}/instructions", summary="按批查询补印指令")
    def list_instructions(batch_id: int):
        with session() as conn:
            if conn.execute("SELECT 1 FROM batches WHERE id = ?", (batch_id,)).fetchone() is None:
                raise HTTPException(404, f"批 {batch_id} 不存在")
            rows = conn.execute(
                "SELECT * FROM instructions WHERE batch_id = ? ORDER BY id", (batch_id,)
            ).fetchall()
        return {
            "batch_id": batch_id,
            "instructions": [
                {
                    "signature_no": r["signature_no"],
                    "sheet_no": r["sheet_no"],
                    "prints": json.loads(r["prints"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ],
        }

    @app.post(
        "/batches/{batch_id}/runs",
        response_model=RunOut,
        status_code=201,
        summary="领趟：按最少换版签发下一趟补印单",
    )
    def issue_run(batch_id: int, payload: RunIn):
        """机长报机上当前版号与请求号，领取下一趟。

        - 只安排已领纸上还没确认印完的面，待印版号至多 6 个；
        - 一趟只用一块版；原为空白的纸等正面确认印完才安排反面；
        - 从机上当前版号算起，按印完这些纸所需换版次数最少的方案发第一趟；
        - 每批最多一趟待确认；同一请求号重领取回原单；
        - 取写锁前先等待规划钩子（测试用），取锁后按最新状态计算，
          因此签发前若有新的领纸或完工记录，会按新状态重算；
        - 签发失败回滚，不留新单。
        """
        if PLANNING_HOOK is not None:
            PLANNING_HOOK()
        if PLANNING_DELAY_SECONDS:
            time.sleep(PLANNING_DELAY_SECONDS)
        with session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = _issue_run_locked(conn, batch_id, payload.request_no, payload.current_plate)
                conn.execute("COMMIT")
                return result
            except Exception:
                _rollback(conn)
                raise

    @app.post(
        "/runs/{run_id}/confirm",
        response_model=RunConfirmOut,
        status_code=200,
        summary="凭单号确认印完",
    )
    def confirm_run(run_id: int):
        """确认一趟印完。重复确认只记一次（already_confirmed=true）。"""
        with session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM print_runs WHERE id = ?", (run_id,)
                ).fetchone()
                if row is None:
                    raise HTTPException(404, f"趟单 {run_id} 不存在")
                if row["status"] == "confirmed":
                    result = RunConfirmOut(
                        run_id=row["id"],
                        batch_id=row["batch_id"],
                        request_no=row["request_no"],
                        status="confirmed",
                        already_confirmed=True,
                        confirmed_at=row["confirmed_at"],
                    )
                else:
                    conn.execute(
                        "UPDATE print_runs SET status = 'confirmed', "
                        "confirmed_at = datetime('now') WHERE id = ?",
                        (run_id,),
                    )
                    row = conn.execute(
                        "SELECT * FROM print_runs WHERE id = ?", (run_id,)
                    ).fetchone()
                    result = RunConfirmOut(
                        run_id=row["id"],
                        batch_id=row["batch_id"],
                        request_no=row["request_no"],
                        status="confirmed",
                        already_confirmed=False,
                        confirmed_at=row["confirmed_at"],
                    )
                conn.execute("COMMIT")
                return result
            except Exception:
                _rollback(conn)
                raise

    @app.get("/runs/{run_id}", response_model=RunOut, summary="按单号查询趟单")
    def get_run(run_id: int):
        with session() as conn:
            row = conn.execute(
                "SELECT * FROM print_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, f"趟单 {run_id} 不存在")
        return _run_from_row(row, replayed=False)

    @app.get("/batches/{batch_id}/runs", summary="按批查询趟单")
    def list_runs(batch_id: int):
        with session() as conn:
            if conn.execute("SELECT 1 FROM batches WHERE id = ?", (batch_id,)).fetchone() is None:
                raise HTTPException(404, f"批 {batch_id} 不存在")
            rows = conn.execute(
                "SELECT * FROM print_runs WHERE batch_id = ? ORDER BY id", (batch_id,)
            ).fetchall()
        return {
            "batch_id": batch_id,
            "runs": [_run_from_row(r, replayed=False).model_dump() for r in rows],
        }

    return app


app = create_app()
