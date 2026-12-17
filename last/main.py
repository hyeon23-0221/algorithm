"""
프림(Prim) 알고리즘 기반 내비게이션 최소 신장 트리(MST) 탐색 백엔드 서버 (FastAPI / Cloud Run 배포용)

- 시작 정점(출발 거점)에서 인접한 미방문 거점 중 최소 가중치 간선을 탐욕적으로 선택해 MST를 확장합니다.
- 각 단계(Step)별 상태 스냅샷(선택 간선, 방문 정점, key 히스토그램, parent, 누적 비용)과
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
    title="NaviFlow Prim MST API",
    description="프림(Prim) 알고리즘 기반 내비게이션 길찾기 및 단계별 시각화 API",
    version="1.0.0",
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
    x: Optional[float] = Field(default=None, description="SVG 캔버스 X 좌표")
    y: Optional[float] = Field(default=None, description="SVG 캔버스 Y 좌표")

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


class PrimRequest(BaseModel):
    """프림 알고리즘 실행 요청 모델"""

    nodes: List[NodeInput] = Field(..., min_length=1, description="전체 거점 목록")
    edges: List[EdgeInput] = Field(default_factory=list, description="전체 도로 간선 목록")
    start_node: str = Field(..., min_length=1, description="탐색 시작 거점 ID")

    @model_validator(mode="after")
    def validate_graph_integrity(self) -> "PrimRequest":
        """정점 중복, 시작 거점 존재 여부 및 간선 정점 유효성 검증"""
        node_ids = [n.id for n in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("중복된 정점 ID가 존재합니다.")

        node_set = set(node_ids)
        self.start_node = self.start_node.strip()
        if self.start_node not in node_set:
            raise ValueError(f"시작 거점 '{self.start_node}'이(가) 정점 목록에 존재하지 않습니다.")

        for edge in self.edges:
            if edge.u not in node_set or edge.v not in node_set:
                raise ValueError(
                    f"간선 ({edge.u} - {edge.v})에 정점 목록에 없는 거점이 포함되어 있습니다."
                )
        return self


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


def _collect_candidate_edges(
    visited_set: set,
    edges: List[EdgeInput],
) -> List[Dict[str, Any]]:
    """
    현재 MST에 포함된 정점(visited_set)과 미방문 정점을 잇는 모든 후보 간선(Cut Edges)을 반환합니다.
    """
    candidates: List[Dict[str, Any]] = []
    for edge in edges:
        u_in = edge.u in visited_set
        v_in = edge.v in visited_set
        if u_in != v_in:
            # visited 쪽 정점을 u, 미방문 쪽 정점을 v로 정렬해 일관되게 표현
            from_node = edge.u if u_in else edge.v
            to_node = edge.v if u_in else edge.u
            candidates.append({
                "u": from_node,
                "v": to_node,
                "weight": edge.weight,
            })
    candidates.sort(key=lambda item: (item["weight"], item["u"], item["v"]))
    return candidates


def run_prim_with_snapshots(request: PrimRequest) -> Dict[str, Any]:
    """
    프림(Prim) 알고리즘을 실행하고 각 단계별 상태 스냅샷을 생성합니다.

    1. 시작 정점의 key를 0으로 초기화하고 나머지 정점은 None(무한대)으로 설정합니다.
    2. 우선순위 큐(최소 힙)에서 가장 작은 key를 가진 미방문 정점을 꺼내 MST에 편입합니다.
    3. 새로 편입된 정점의 인접 간선을 검사하여 미방문 정점의 key와 parent를 갱신합니다.
    4. 매 단계마다 시각화용 스냅샷과 실행 시간, 연산 횟수를 기록합니다.
    """
    t_start = time.perf_counter()

    node_ids = [n.id for n in request.nodes]
    vertex_count = len(node_ids)
    edge_count = len(request.edges)

    # 무방향 인접 리스트 구성: {정점: [(인접정점, 가중치), ...]}
    adjacency: Dict[str, List[tuple]] = {nid: [] for nid in node_ids}
    for edge in request.edges:
        adjacency[edge.u].append((edge.v, edge.weight))
        adjacency[edge.v].append((edge.u, edge.weight))

    # 프림 알고리즘 핵심 상태 변수 초기화
    key: Dict[str, Optional[float]] = {nid: None for nid in node_ids}
    parent: Dict[str, Optional[str]] = {nid: None for nid in node_ids}
    visited_order: List[str] = []
    visited_set: set = set()
    mst_edges: List[Dict[str, Any]] = []
    total_cost: float = 0.0
    operations_count: int = 0
    steps: List[Dict[str, Any]] = []

    # 시작 거점 초기화
    start_id = request.start_node
    key[start_id] = 0.0
    operations_count += 1

    # 최소 힙: (가중치, 정점ID, 부모정점ID)
    min_heap: List[tuple] = [(0.0, start_id, None)]

    def record_snapshot(
        action: str,
        description: str,
        current_node: Optional[str],
        selected_edge: Optional[Dict[str, Any]],
    ) -> None:
        """현재 시점의 알고리즘 상태를 불변 스냅샷으로 저장"""
        elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 4)
        steps.append({
            "step": len(steps) + 1,
            "action": action,
            "description": description,
            "current_node": current_node,
            "selected_edge": dict(selected_edge) if selected_edge else None,
            "visited": list(visited_order),
            "candidate_edges": _collect_candidate_edges(visited_set, request.edges),
            "mst_edges": [dict(e) for e in mst_edges],
            "key": dict(key),
            "parent": dict(parent),
            "total_cost": round(total_cost, 4),
            "elapsed_ms": elapsed_ms,
            "operations_count": operations_count,
            "complexity_progress": _build_complexity_progress(
                operations_count, vertex_count, edge_count
            ),
        })

    # Step 1: 초기 상태 기록
    record_snapshot(
        action="init",
        description=f"시작 거점 '{start_id}'의 연결 비용(key)을 0으로 초기화하고 탐색을 준비합니다.",
        current_node=start_id,
        selected_edge=None,
    )

    # 우선순위 큐 기반 프림 MST 확장 루프
    while min_heap and len(visited_set) < vertex_count:
        weight, u, p_node = heapq.heappop(min_heap)
        operations_count += 1

        # 이미 MST에 포함된 정점이면 건너뜀 (Lazy Deletion)
        if u in visited_set:
            continue

        # 정점 u를 MST에 편입
        visited_set.add(u)
        visited_order.append(u)

        selected_edge_info: Optional[Dict[str, Any]] = None
        if p_node is not None:
            selected_edge_info = {"u": p_node, "v": u, "weight": weight}
            mst_edges.append(selected_edge_info)
            total_cost += weight
            step_desc = (
                f"최소 비용 간선 ({p_node} → {u}, 비용 {weight})을 선택하여 "
                f"거점 '{u}'를 MST에 편입했습니다."
            )
        else:
            step_desc = f"출발 거점 '{u}'를 MST 루트로 확정하고 인접 도로를 탐색합니다."

        # 인접 미방문 정점의 key 및 parent 갱신
        updated_neighbors: List[str] = []
        for v, edge_w in adjacency[u]:
            operations_count += 1
            if v not in visited_set:
                current_v_key = key[v]
                if current_v_key is None or edge_w < current_v_key:
                    key[v] = edge_w
                    parent[v] = u
                    heapq.heappush(min_heap, (edge_w, v, u))
                    operations_count += 1
                    updated_neighbors.append(f"{v}({edge_w})")

        if updated_neighbors:
            step_desc += f" 인접 후보 갱신: {', '.join(updated_neighbors)}"

        record_snapshot(
            action="select_vertex",
            description=step_desc,
            current_node=u,
            selected_edge=selected_edge_info,
        )

    is_connected = len(visited_set) == vertex_count
    total_elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 4)

    # 최종 완료 스냅샷 보강 (전체 연결 여부 안내)
    final_desc = (
        f"모든 거점({vertex_count}개) 연결 완료 · 최소 신장 트리 총 비용 {round(total_cost, 4)}"
        if is_connected
        else f"연결 가능한 거점({len(visited_set)}/{vertex_count}개) 탐색 완료 · 비연결 거점이 존재합니다."
    )
    record_snapshot(
        action="complete",
        description=final_desc,
        current_node=visited_order[-1] if visited_order else start_id,
        selected_edge=mst_edges[-1] if mst_edges else None,
    )

    return {
        "status": "success",
        "start_node": start_id,
        "total_cost": round(total_cost, 4),
        "mst_edges": mst_edges,
        "is_connected": is_connected,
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


@app.post("/api/prim")
def solve_prim(request: PrimRequest) -> Dict[str, Any]:
    """
    클라이언트로부터 전달받은 그래프 데이터를 바탕으로 프림 알고리즘을 실행하고
    단계별 시각화 스냅샷을 반환합니다.
    """
    try:
        return run_prim_with_snapshots(request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"서버 내부 오류: {exc}") from exc
