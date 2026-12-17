"""
A* (A-Star) 알고리즘 기반 내비게이션 최단 경로 탐색 백엔드 서버 (FastAPI / Cloud Run 배포용)

- 출발 거점(start_node)에서 도착 거점(goal_node)까지 실제 누적 비용 g(n)과
  휴리스틱 추정 비용 h(n)(유클리드 거리 기반)의 합 f(n) = g(n) + h(n)을 최소화하며 탐색합니다.
- 각 단계(Step)별 상태 스냅샷(Open Set, Closed Set, g/h/f 히스토그램, parent, 최단 경로)과
  실행 소요 시간(elapsed_ms), 누적 연산 횟수, 시간 복잡도 진행 상태를 반환합니다.
"""

import heapq
import math
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator, model_validator


# FastAPI 애플리케이션 인스턴스 생성
app = FastAPI(
    title="NaviFlow A* Navigation API",
    description="A* (A-Star) 알고리즘 기반 내비게이션 길찾기 및 단계별 시각화 API",
    version="2.0.0",
)

# GAS 및 웹 클라이언트 연동을 위한 CORS 미들웨어 설정
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class NodeInput(BaseModel):
    """그래프의 거점(정점) 입력 모델"""

    id: str = Field(..., min_length=1, max_length=32, description="정점 고유 식별자")
    label: Optional[str] = Field(default=None, max_length=64, description="화면 표시용 거점 이름")
    x: Optional[float] = Field(default=0.0, description="SVG 캔버스 X 좌표")
    y: Optional[float] = Field(default=0.0, description="SVG 캔버스 Y 좌표")

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        """정점 ID 앞뒤 공백 제거 및 빈 문자열 검증"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("정점 ID는 비어 있을 수 없습니다.")
        return cleaned


class EdgeInput(BaseModel):
    """그래프의 도로(간선) 입력 모델"""

    u: str = Field(..., min_length=1, description="출발 정점 ID")
    v: str = Field(..., min_length=1, description="도착 정점 ID")
    weight: float = Field(..., gt=0, description="도로 가중치(거리 또는 소요 시간, 0보다 커야 함)")

    @field_validator("u", "v")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        """간선 양 끝 정점 ID 공백 제거"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("간선의 정점 ID는 비어 있을 수 없습니다.")
        return cleaned

    @model_validator(mode="after")
    def validate_no_self_loop(self) -> "EdgeInput":
        """자기 자신으로 향하는 간선(Self-loop) 방지"""
        if self.u == self.v:
            raise ValueError(f"자기 자신으로 연결되는 간선({self.u} -> {self.v})은 허용되지 않습니다.")
        return self


class AStarRequest(BaseModel):
    """A* 알고리즘 실행 요청 모델"""

    nodes: List[NodeInput] = Field(..., min_length=1, description="전체 거점 목록")
    edges: List[EdgeInput] = Field(default_factory=list, description="전체 도로 간선 목록")
    start_node: str = Field(..., min_length=1, description="출발 거점 ID")
    goal_node: str = Field(..., min_length=1, description="도착 거점 ID")

    @model_validator(mode="after")
    def validate_graph_integrity(self) -> "AStarRequest":
        """정점 중복, 출발/도착 거점 존재 여부 및 간선 정점 유효성 검증"""
        node_ids = [n.id for n in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("중복된 정점 ID가 존재합니다.")

        node_set = set(node_ids)
        self.start_node = self.start_node.strip()
        self.goal_node = self.goal_node.strip()

        if self.start_node not in node_set:
            raise ValueError(f"출발 거점 '{self.start_node}'이(가) 정점 목록에 존재하지 않습니다.")
        if self.goal_node not in node_set:
            raise ValueError(f"도착 거점 '{self.goal_node}'이(가) 정점 목록에 존재하지 않습니다.")

        for edge in self.edges:
            if edge.u not in node_set or edge.v not in node_set:
                raise ValueError(
                    f"간선 ({edge.u} - {edge.v})에 정점 목록에 없는 거점이 포함되어 있습니다."
                )
        return self


def _heuristic(node_a: NodeInput, node_b: NodeInput) -> float:
    """
    두 거점 간의 유클리드 거리를 기반으로 한 휴리스틱 h(n)을 계산합니다.
    SVG 좌표(약 0~800) 스케일을 도로 가중치 스케일과 맞추기 위해 100으로 정규화합니다.
    """
    ax = node_a.x if node_a.x is not None else 0.0
    ay = node_a.y if node_a.y is not None else 0.0
    bx = node_b.x if node_b.x is not None else 0.0
    by = node_b.y if node_b.y is not None else 0.0
    return round(math.hypot(ax - bx, ay - by) / 100.0, 2)


def _reconstruct_path(parent: Dict[str, Optional[str]], target: str) -> List[str]:
    """parent 맵을 역추적하여 시작 거점부터 target까지의 경로를 복원합니다."""
    path: List[str] = []
    curr: Optional[str] = target
    seen = set()
    while curr is not None and curr not in seen:
        seen.add(curr)
        path.append(curr)
        curr = parent.get(curr)
    path.reverse()
    return path


def _path_to_edges(path: List[str], weight_lookup: Dict[tuple, float]) -> List[Dict[str, Any]]:
    """정점 경로 리스트를 간선 리스트([{u, v, weight}, ...])로 변환합니다."""
    edges: List[Dict[str, Any]] = []
    for idx in range(len(path) - 1):
        u, v = path[idx], path[idx + 1]
        w = weight_lookup.get((u, v), weight_lookup.get((v, u), 0.0))
        edges.append({"u": u, "v": v, "weight": w})
    return edges


def _build_complexity_progress(
    operations_count: int,
    vertex_count: int,
    edge_count: int,
) -> Dict[str, Any]:
    """
    현재 누적 연산 횟수를 바탕으로 시간 복잡도 O(E log V) 및 O(V^2) 대비 진행 상태를 계산합니다.
    """
    log_v = math.log2(vertex_count) if vertex_count > 1 else 1.0
    e_log_v_bound = max(1.0, round(edge_count * log_v, 2))
    v_squared_bound = max(1, vertex_count * vertex_count)

    return {
        "operations_count": operations_count,
        "e_log_v_bound": e_log_v_bound,
        "v_squared_bound": v_squared_bound,
        "e_log_v_ratio": round(min(1.0, operations_count / e_log_v_bound), 4),
        "v_squared_ratio": round(min(1.0, operations_count / v_squared_bound), 4),
        "formula_heap": "O(E log V)",
        "formula_matrix": "O(V^2)",
    }


def run_astar_with_snapshots(request: AStarRequest) -> Dict[str, Any]:
    """
    A* (A-Star) 알고리즘을 실행하고 각 단계별 상태 스냅샷을 생성합니다.

    1. 출발 거점의 g=0, h=heuristic(start, goal), f=g+h로 초기화하고 Open Set(최소 힙)에 삽입합니다.
    2. Open Set에서 f(n)이 가장 작은 거점 u를 꺼내 Closed Set에 추가합니다.
    3. u가 도착 거점(goal_node)이면 탐색을 종료하고 최단 경로를 확정합니다.
    4. u의 인접 거점 v에 대해 g(u)+w < g(v)이면 g, f, parent를 갱신하고 Open Set에 추가합니다.
    5. 매 단계마다 시각화용 스냅샷과 실행 시간, 연산 횟수를 기록합니다.
    """
    t_start = time.perf_counter()

    node_map: Dict[str, NodeInput] = {n.id: n for n in request.nodes}
    node_ids = [n.id for n in request.nodes]
    vertex_count = len(node_ids)
    edge_count = len(request.edges)

    start_id = request.start_node
    goal_id = request.goal_node
    goal_node_obj = node_map[goal_id]

    # 무방향 인접 리스트 및 가중치 조회 테이블 구성
    adjacency: Dict[str, List[tuple]] = {nid: [] for nid in node_ids}
    weight_lookup: Dict[tuple, float] = {}
    for edge in request.edges:
        adjacency[edge.u].append((edge.v, edge.weight))
        adjacency[edge.v].append((edge.u, edge.weight))
        weight_lookup[(edge.u, edge.v)] = edge.weight
        weight_lookup[(edge.v, edge.u)] = edge.weight

    # 각 거점의 휴리스틱 h(n) 사전 계산
    h_score: Dict[str, float] = {
        nid: _heuristic(node_map[nid], goal_node_obj) for nid in node_ids
    }
    g_score: Dict[str, Optional[float]] = {nid: None for nid in node_ids}
    f_score: Dict[str, Optional[float]] = {nid: None for nid in node_ids}
    parent: Dict[str, Optional[str]] = {nid: None for nid in node_ids}

    closed_order: List[str] = []
    closed_set: set = set()
    operations_count: int = 0
    steps: List[Dict[str, Any]] = []

    # 출발 거점 초기화
    g_score[start_id] = 0.0
    f_score[start_id] = round(h_score[start_id], 4)
    operations_count += 1

    # 우선순위 큐 (Open Set): (f_score, h_score, 정점ID)
    open_heap: List[tuple] = [(f_score[start_id], h_score[start_id], start_id)]
    open_set_ids: set = {start_id}

    def _build_open_queue_list() -> List[Dict[str, Any]]:
        """현재 Open Set에 대기 중인 후보 거점들의 g, h, f 목록을 정렬해 반환"""
        items = []
        for nid in open_set_ids:
            if nid not in closed_set and f_score[nid] is not None:
                items.append({
                    "id": nid,
                    "g": round(g_score[nid], 2),
                    "h": round(h_score[nid], 2),
                    "f": round(f_score[nid], 2),
                })
        items.sort(key=lambda x: (x["f"], x["h"], x["id"]))
        return items

    def record_snapshot(
        action: str,
        description: str,
        current_node: Optional[str],
        active_edges: List[Dict[str, Any]],
        final_path: List[str],
    ) -> None:
        """현재 시점의 A* 알고리즘 상태를 불변 스냅샷으로 저장"""
        elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 4)
        curr_g = g_score.get(current_node) if current_node else 0.0
        steps.append({
            "step": len(steps) + 1,
            "action": action,
            "description": description,
            "current_node": current_node,
            "closed_set": list(closed_order),
            "open_set": _build_open_queue_list(),
            "active_edges": [dict(e) for e in active_edges],
            "final_path": list(final_path),
            "path_edges": _path_to_edges(final_path, weight_lookup) if len(final_path) > 1 else [],
            "g_score": dict(g_score),
            "h_score": dict(h_score),
            "f_score": dict(f_score),
            "parent": dict(parent),
            "total_cost": round(curr_g if curr_g is not None else 0.0, 4),
            "elapsed_ms": elapsed_ms,
            "operations_count": operations_count,
            "complexity_progress": _build_complexity_progress(
                operations_count, vertex_count, edge_count
            ),
        })

    # Step 1: 초기 상태 스냅샷
    record_snapshot(
        action="init",
        description=(
            f"출발 거점 '{start_id}'의 g=0, h={h_score[start_id]}, "
            f"f={f_score[start_id]}으로 초기화하여 Open Set에 등록합니다."
        ),
        current_node=start_id,
        active_edges=[],
        final_path=[start_id],
    )

    found_goal = False
    while open_heap:
        curr_f, _, u = heapq.heappop(open_heap)
        operations_count += 1

        if u in closed_set:
            continue

        open_set_ids.discard(u)
        closed_set.add(u)
        closed_order.append(u)

        current_path = _reconstruct_path(parent, u)
        active_edges_step: List[Dict[str, Any]] = []

        # 도착 거점 도달 시 즉시 최단 경로 확정
        if u == goal_id:
            found_goal = True
            record_snapshot(
                action="goal_reached",
                description=(
                    f"도착 거점 '{goal_id}' 도달 · 최단 경로({' → '.join(current_path)}, "
                    f"총 비용 {round(g_score[goal_id], 4)}) 확정"
                ),
                current_node=u,
                active_edges=_path_to_edges(current_path, weight_lookup),
                final_path=current_path,
            )
            break

        # 인접 거점 탐색 및 g(v), f(v) 완화(Relaxation)
        updated_neighbors: List[str] = []
        for v, edge_w in adjacency[u]:
            operations_count += 1
            if v in closed_set:
                continue

            active_edges_step.append({"u": u, "v": v, "weight": edge_w})
            tentative_g = round((g_score[u] or 0.0) + edge_w, 4)

            if g_score[v] is None or tentative_g < g_score[v]:
                g_score[v] = tentative_g
                f_score[v] = round(tentative_g + h_score[v], 4)
                parent[v] = u
                heapq.heappush(open_heap, (f_score[v], h_score[v], v))
                open_set_ids.add(v)
                operations_count += 1
                updated_neighbors.append(f"{v}(f={f_score[v]})")

        step_desc = f"f(n) 최소 거점 '{u}'(g={g_score[u]}, f={f_score[u]}) 선택 · Closed Set 편입"
        if updated_neighbors:
            step_desc += f" · Open Set 갱신: {', '.join(updated_neighbors)}"

        record_snapshot(
            action="explore",
            description=step_desc,
            current_node=u,
            active_edges=active_edges_step,
            final_path=current_path,
        )

    total_elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 4)
    final_path = _reconstruct_path(parent, goal_id) if found_goal else []
    final_cost = round(g_score[goal_id], 4) if found_goal and g_score[goal_id] is not None else 0.0

    if not found_goal:
        record_snapshot(
            action="unreachable",
            description=f"출발 거점 '{start_id}'에서 도착 거점 '{goal_id}'로 도달할 수 있는 경로가 없습니다.",
            current_node=closed_order[-1] if closed_order else start_id,
            active_edges=[],
            final_path=[],
        )

    return {
        "status": "success",
        "algorithm": "A*",
        "start_node": start_id,
        "goal_node": goal_id,
        "found": found_goal,
        "total_cost": final_cost,
        "final_path": final_path,
        "path_edges": _path_to_edges(final_path, weight_lookup) if found_goal else [],
        "total_steps": len(steps),
        "total_elapsed_ms": total_elapsed_ms,
        "complexity_info": _build_complexity_progress(
            operations_count, vertex_count, edge_count
        ),
        "steps": steps,
    }


@app.get("/health")
def health_check() -> Dict[str, str]:
    """Cloud Run 헬스 체크 엔드포인트"""
    return {"status": "ok"}


@app.post("/api/astar")
def solve_astar(request: AStarRequest) -> Dict[str, Any]:
    """
    클라이언트로부터 전달받은 그래프 데이터를 바탕으로 A* 알고리즘을 실행하고
    단계별 시각화 스냅샷을 반환합니다.
    """
    try:
        return run_astar_with_snapshots(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"서버 내부 오류: {exc}") from exc
