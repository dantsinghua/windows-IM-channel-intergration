"""Access each Store through its owning transaction context."""
from contextlib import contextmanager
from typing import Any, Iterator


@contextmanager
def store_transaction(store) -> Iterator[Any]:
    """薄封装:复用 ``Store`` 自己的事务与写锁(文件所有权约束:不往 ``store/`` 里加方法)。"""
    with store._tx() as connection:  # noqa: SLF001 - 见 docstring
        yield connection

def write_sql(store, sql, params):
    """Execute one write under the owner's transaction and return its cursor."""
    with store._tx() as connection:
        return connection.execute(sql, params)


def write_count(store, sql, *bindings):
    """Return the number of affected rows before leaving the owning transaction."""
    with store._tx() as connection:
        return connection.execute(sql, *bindings).rowcount
