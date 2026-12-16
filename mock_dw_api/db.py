"""
mock_dw_api 数据库连接与公共维度/过滤白名单构建工具

注意：所有动态 GROUP BY / WHERE 列名均通过严格白名单映射，绝不直接拼接用户输入。
"""

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.mysql_client_manager import dw_mysql_client_manager

ALLOWED_CURRENCIES = {"USD", "CNY", "EUR", "GBP", "JPY"}


async def get_dw_session() -> AsyncGenerator[AsyncSession, None]:
    assert dw_mysql_client_manager.session_factory is not None
    async with dw_mysql_client_manager.session_factory() as session:
        yield session


def build_filter_clauses(
    filters: dict[str, list[str]],
    column_map: dict[str, str],
    params: dict,
    prefix: str = "flt",
) -> list[str]:
    """根据白名单字段映射构建参数化 IN 条件"""
    clauses: list[str] = []
    for key, values in (filters or {}).items():
        if key not in column_map or not values:
            continue
        col_expr = column_map[key]
        bind_names: list[str] = []
        for idx, val in enumerate(values):
            bname = f"{prefix}_{key}_{idx}"
            params[bname] = val
            bind_names.append(f":{bname}")
        clauses.append(f"{col_expr} IN ({', '.join(bind_names)})")
    return clauses


def build_group_by(
    group_by: list[str],
    column_map: dict[str, str],
) -> tuple[list[str], list[str], list[str]]:
    """
    返回 (select_exprs, group_exprs, valid_keys)
    """
    select_exprs: list[str] = []
    group_exprs: list[str] = []
    valid_keys: list[str] = []
    for dim in group_by or []:
        if dim in column_map and dim not in valid_keys:
            expr = column_map[dim]
            select_exprs.append(f"{expr} AS {dim}")
            group_exprs.append(expr)
            valid_keys.append(dim)
    return select_exprs, group_exprs, valid_keys
