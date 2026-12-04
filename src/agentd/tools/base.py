"""工具协议与结果类型。

为什么用 Protocol 而不是 ABC：工具实现散落在多个模块，甚至可能由第三方
提供。Protocol 是结构化类型，实现方不需要 import 我们的基类就能满足约束，
mypy 照样能查。ABC 会强迫每个实现都继承一次，多一层无意义的耦合。

ToolContext 里放 workdir 而不是让每个工具自己算路径：路径沙箱是安全边界，
只能有一个地方定义它。工具自己拼路径，迟早有人写出 `../../etc/passwd`。

name / description / parameters / timeout 全部标成 ClassVar：它们是**类级
常量**，每个工具一份，从不按实例变化。标成实例变量会让 mypy 认为实现方
（写成 ClassVar）不符合协议，报
`Protocol member Tool.parameters expected instance variable, got class variable`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Protocol, runtime_checkable


@dataclass(slots=True)
class ToolContext:
    """工具执行上下文。由调用方构造，工具只读。"""

    task_id: str
    trace_id: str
    workdir: Path
    """所有文件操作的根。工具不允许越出这个目录。"""

    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolResult:
    """工具执行结果。

    约定：**工具不抛异常**。任何失败都通过 ok=False + error 表达。
    这样循环层只有一条错误处理路径，不会出现「有的工具抛、有的返回」
    这种让调用方写两遍 try 的情况。
    """

    ok: bool
    data: Any = None
    error: str | None = None

    @classmethod
    def success(cls, data: Any = None) -> ToolResult:
        return cls(ok=True, data=data)

    @classmethod
    def failure(cls, error: str) -> ToolResult:
        return cls(ok=False, error=error)


@runtime_checkable
class Tool(Protocol):
    """一个可被 Agent 调用的工具。

    name 必须全局唯一，registry 会拒绝重名注册。
    parameters 是 JSON Schema（object 类型），用于给模型描述参数并做校验。
    """

    name: ClassVar[str]
    description: ClassVar[str]
    parameters: ClassVar[dict[str, Any]]
    timeout: ClassVar[float]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult: ...


def resolve_in_workdir(ctx: ToolContext, relative: str) -> Path:
    """把相对路径解析到 workdir 内，越界直接抛 ValueError。

    用 resolve() 而不是简单的字符串拼接：`a/../../b` 这种要靠真实路径
    归一化才能判断，字符串比较会被 `..` 骗过去。软链接也要 resolve 掉，
    否则一个指向 /etc 的软链接就能绕过检查。

    注意 resolve 会跟随软链接，所以对不存在的路径用 strict=False。
    """
    root = ctx.workdir.resolve()
    target = (root / relative).resolve()

    if target != root and root not in target.parents:
        raise ValueError(f"路径越界：{relative} 解析后落在 {target}，不在 {root} 之内")
    return target
