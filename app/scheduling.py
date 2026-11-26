"""机上排班核心规则（最少换版）。

机长在每趟开始时报当前机上版号，服务为其挑出本趟要印的面，并给出把所有
待印面印完所需的最少总换版次数。

领域规则：
- 一趟只用一块版：选中某块版后，本趟把当前可安排的、用这块版的面全部印完；
- 原为空白的纸（领纸时两面都待印）必须等正面确认印完，反面才可安排；
- 连续两趟用同一块版不算换版；从机上当前版号算起，首趟若与当前版相同则
  不产生换版；
- 待印版号（所有未印完面涉及的不同版号，含尚未可安排的反面）至多 6 个。

算法：在“剩余待印面 + 当前机上版号”的状态空间上做记忆化 DFS。每步选一块
当前有可安排面的版号，印掉它当前全部可安排面，代价 = 0/1（是否与上一趟同版）。
由于一块版在同一时刻的可安排面一次印完严格不劣于拆开印，枚举每块版一步即可
覆盖最优解；空白纸的反面只会在其正面那趟跑完后解锁，因此状态深度有界。
"""
from __future__ import annotations

from dataclasses import dataclass

FRONT = "正面"
BACK = "反面"

# 机上同时允许的待印版号上限
MAX_PENDING_PLATES = 6


@dataclass(frozen=True)
class PendingFace:
    """一张已领纸上一个尚未确认印完的面。"""

    sheet_no: str
    signature_no: str
    side: str  # 正面 / 反面
    plate: str
    blank_origin: bool  # 原纸是否为空白纸（空白纸反面受正面完工约束）


@dataclass(frozen=True)
class RunSpec:
    """一趟活：一块版、若干待印面。"""

    plate: str
    faces: tuple[PendingFace, ...]


def is_available(face: PendingFace, remaining: frozenset[PendingFace]) -> bool:
    """该面在当前剩余集合下是否可安排。

    空白纸的反面必须等同纸正面也……即正面已不在剩余集合（已确认印完）后才可
    安排；其余面（单面补印、空白纸正面）随时可安排。
    """
    if face.blank_origin and face.side == BACK:
        # 正面版号与反面不同，按纸号 + 正面查找；正面仍在剩余集合即尚未完工
        return not any(
            f.sheet_no == face.sheet_no and f.side == FRONT for f in remaining
        )
    return True


def distinct_plates(faces: list[PendingFace] | frozenset[PendingFace]) -> list[str]:
    """全部待印面涉及的不同版号（含被正面挡住、暂不可安排的反面）。"""
    return sorted({f.plate for f in faces})


def plan_runs(
    faces: list[PendingFace], current_plate: str
) -> tuple[int, list[RunSpec]]:
    """求从 current_plate 起印完 faces 的最少换版方案。

    返回 (预计总换版次数, 趟次清单)。faces 为空时返回 (0, [])。
    """
    remaining = frozenset(faces)
    if not remaining:
        return 0, []

    memo: dict[tuple[frozenset[PendingFace], str], tuple[int, tuple[str, ...]]] = {}

    def search(
        state: frozenset[PendingFace], plate_on_press: str
    ) -> tuple[int, tuple[str, ...]]:
        """返回 (最少换版数, 后续趟次的版号序列)。"""
        if not state:
            return 0, ()
        key = (state, plate_on_press)
        if key in memo:
            return memo[key]

        best: tuple[int, tuple[str, ...]] | None = None
        for plate in distinct_plates(state):
            available = tuple(
                sorted(
                    (f for f in state if f.plate == plate and is_available(f, state)),
                    key=lambda f: (f.sheet_no, f.side, f.signature_no),
                )
            )
            if not available:
                continue  # 该版的面都还被正面完工约束挡住
            step_cost = 0 if plate == plate_on_press else 1
            sub_cost, sub_path = search(state.difference(available), plate)
            candidate = (step_cost + sub_cost, (plate,) + sub_path)
            if best is None or candidate < best:
                best = candidate

        assert best is not None, "存在待印面却没有任何可安排的版号，状态不合法"
        memo[key] = best
        return best

    total_changes, plate_sequence = search(remaining, current_plate)

    # 按最优版号序列回放，组装每趟的面清单
    runs: list[RunSpec] = []
    state = remaining
    for plate in plate_sequence:
        available = tuple(
            sorted(
                (f for f in state if f.plate == plate and is_available(f, state)),
                key=lambda f: (f.sheet_no, f.side, f.signature_no),
            )
        )
        runs.append(RunSpec(plate=plate, faces=available))
        state = state.difference(available)
    return total_changes, runs
