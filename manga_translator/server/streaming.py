import asyncio
import io
import pickle


class _RestrictedUnpickler(pickle.Unpickler):
    """限制 pickle 可加载的类，防止恶意字节流触发 RCE。

    data 来自受信的内部 executor 实例，但若 executor 被攻破或流量被篡改，
    pickle.loads 任意字节流可执行任意代码。此处只放行基础类型与 PIL Image。
    """
    def find_class(self, module, name):
        full = f"{module}.{name}"
        if full in ('builtins.dict', 'builtins.list', 'builtins.tuple', 'builtins.set',
                    'builtins.frozenset', 'builtins.bytes', 'builtins.bytearray', 'builtins.str',
                    'builtins.int', 'builtins.float', 'builtins.bool', 'builtins.complex'):
            return super().find_class(module, name)
        if module == 'PIL.Image' and name == 'Image':
            return super().find_class(module, name)
        raise pickle.UnpicklingError(f"global '{full}' is forbidden in restricted unpickler")


def _safe_loads(data: bytes):
    """用受限 unpickler 反序列化，拒绝非白名单类。"""
    return _RestrictedUnpickler(io.BytesIO(data)).load()


async def stream(messages):
    while True:
        message = await messages.get()
        yield message
        if message[0] == 0 or message[0] == 2:
            break

def notify(code: int, data: bytes, transform_to_bytes, messages: asyncio.Queue):
    if code == 0:
        result_bytes = transform_to_bytes(_safe_loads(data))
        encoded_result = b'\x00' + len(result_bytes).to_bytes(4, 'big') + result_bytes
        messages.put_nowait(encoded_result)
    else:
        encoded_result =code.to_bytes(1, 'big') + len(data).to_bytes(4, 'big') + data
        messages.put_nowait(encoded_result)