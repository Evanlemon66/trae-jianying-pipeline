"""a/b/c 清理策略；调用方选择策略，不再手拼危险 scope。"""
from __future__ import annotations

from . import scopes as S

POLICIES = ("a", "b", "c")


def select(policy: str = "", include_drafts: bool = False,
           include_logs: bool = False) -> tuple:
    """a=成功后清归档，b=失败彻底重置，c=保留串流续跑现场。

    c 默认什么也不删；只有显式 include_logs 才允许清日志，缓存/状态/草稿永不纳入。
    """
    if not policy:
        scopes = list(S.DEFAULT_SCOPES)
    elif policy == "a":
        scopes = [S.LOG, S.INTERMEDIATE, S.ARTIFACT]
    elif policy == "b":
        scopes = [S.LOG, S.INTERMEDIATE, S.STATE, S.ARTIFACT]
    elif policy == "c":
        scopes = [S.LOG] if include_logs else []
    else:
        raise ValueError("policy 只能是 a / b / c")
    if include_drafts and policy != "c":
        scopes.append(S.DRAFT)
    return tuple(dict.fromkeys(scopes))


def check_request(policy: str, *, mode: str = "", confirmed_upload: bool = False,
                  confirmed_archive: bool = False) -> None:
    if policy == "a" and not (confirmed_upload and confirmed_archive):
        raise ValueError("a 策略需显式 --confirmed-upload 与 --confirmed-archive")
    if policy == "c" and mode != "stream":
        raise ValueError("c 策略仅适用于串流清理")
