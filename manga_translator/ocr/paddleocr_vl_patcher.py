"""
PaddleOCR-VL 模型文件自动修补工具

在加载模型前自动应用必要的修改，避免手动修改模型文件
"""

import os
import sys
import types


def patch_paddleocr_vl_files(model_path: str):
    """
    自动修补 PaddleOCR-VL 模型文件

    仅对 modeling_paddleocr_vl.py 做最小必要修改：
    - 注释掉 @check_model_inputs 装饰器
    - 兼容 transformers 4.57+ 的 create_causal_mask 参数名变更

    不再生成会污染 sys.modules 的 __init__.py；模块别名注册改由
    register_ernie_modules() 在 Python 代码中完成，避免生成的文件
    被意外导入时产生全局副作用。

    Args:
        model_path: 模型目录路径
    """
    # 确保 __init__.py 存在（作为包标识），但内容保持最小化，不污染 sys.modules
    init_file = os.path.join(model_path, '__init__.py')
    minimal_init = '# PaddleOCR-VL 自定义模型包\n'
    need_write = True
    if os.path.exists(init_file):
        try:
            with open(init_file, 'r', encoding='utf-8') as f:
                existing = f.read()
        except Exception:
            existing = ''
        # 如果已存在的 __init__.py 含有旧版本污染 sys.modules 的代码，则覆盖为最小版本
        if 'sys.modules' in existing and 'transformers.models.ernie4_5' in existing:
            need_write = True
        else:
            need_write = False
    if need_write:
        with open(init_file, 'w', encoding='utf-8') as f:
            f.write(minimal_init)

    # 修补 modeling_paddleocr_vl.py 文件（注释掉 @check_model_inputs 装饰器）
    modeling_file = os.path.join(model_path, 'modeling_paddleocr_vl.py')
    if os.path.exists(modeling_file):
        with open(modeling_file, 'r', encoding='utf-8') as f:
            content = f.read()
        changed = False

        # 检查是否需要修补
        if '@check_model_inputs' in content and '# @check_model_inputs' not in content:
            # 替换 @check_model_inputs 为注释
            content = content.replace(
                '    @check_model_inputs',
                '    # @check_model_inputs  # 注释掉此装饰器以避免参数检查问题'
            )
            changed = True

        # transformers 4.57+ 的 create_causal_mask 参数名从 inputs_embeds 改为 input_embeds
        legacy_mask_block = """        causal_mask = create_causal_mask(
            config=self.config,
            inputs_embeds=inputs_embeds,
            attention_mask=attention_mask,
            past_key_values=past_key_values,
            position_ids=position_ids,
            cache_position=cache_position,
        )"""
        patched_mask_block = """        causal_mask = create_causal_mask(
            config=self.config,
            input_embeds=inputs_embeds,
            attention_mask=attention_mask,
            past_key_values=past_key_values,
            position_ids=position_ids,
            cache_position=cache_position,
        )"""
        if legacy_mask_block in content:
            content = content.replace(legacy_mask_block, patched_mask_block)
            changed = True

        # 上面的兼容修补只应作用于 create_causal_mask，其他 forward / generation 调用仍需保留 inputs_embeds
        accidental_replacements = (
            (
                """        outputs: BaseModelOutputWithPast = self.model(
            input_ids=input_ids,
            attention_mask=attention_mask,
            position_ids=position_ids,
            past_key_values=past_key_values,
            input_embeds=inputs_embeds,
            use_cache=use_cache,
            cache_position=cache_position,
            **kwargs,
        )""",
                """        outputs: BaseModelOutputWithPast = self.model(
            input_ids=input_ids,
            attention_mask=attention_mask,
            position_ids=position_ids,
            past_key_values=past_key_values,
            inputs_embeds=inputs_embeds,
            use_cache=use_cache,
            cache_position=cache_position,
            **kwargs,
        )""",
            ),
            (
                """        outputs = self.model(
            input_ids=None,
            position_ids=position_ids,
            attention_mask=attention_mask,
            past_key_values=past_key_values,
            input_embeds=inputs_embeds,
            use_cache=use_cache,
            output_attentions=output_attentions,
            output_hidden_states=output_hidden_states,
            return_dict=return_dict,
            **kwargs,
        )""",
                """        outputs = self.model(
            input_ids=None,
            position_ids=position_ids,
            attention_mask=attention_mask,
            past_key_values=past_key_values,
            inputs_embeds=inputs_embeds,
            use_cache=use_cache,
            output_attentions=output_attentions,
            output_hidden_states=output_hidden_states,
            return_dict=return_dict,
            **kwargs,
        )""",
            ),
            (
                """        model_inputs = super().prepare_inputs_for_generation(
            input_ids,
            past_key_values=past_key_values,
            attention_mask=attention_mask,
            input_embeds=inputs_embeds,
            cache_position=cache_position,
            position_ids=position_ids,
            pixel_values=pixel_values,
            pixel_values_videos=pixel_values_videos,
            image_grid_thw=image_grid_thw,
            video_grid_thw=video_grid_thw,
            second_per_grid_ts=second_per_grid_ts,
            use_cache=use_cache,
            **kwargs,
        )""",
                """        model_inputs = super().prepare_inputs_for_generation(
            input_ids,
            past_key_values=past_key_values,
            attention_mask=attention_mask,
            inputs_embeds=inputs_embeds,
            cache_position=cache_position,
            position_ids=position_ids,
            pixel_values=pixel_values,
            pixel_values_videos=pixel_values_videos,
            image_grid_thw=image_grid_thw,
            video_grid_thw=video_grid_thw,
            second_per_grid_ts=second_per_grid_ts,
            use_cache=use_cache,
            **kwargs,
        )""",
            ),
        )
        for bad_block, good_block in accidental_replacements:
            if bad_block in content:
                content = content.replace(bad_block, good_block)
                changed = True

        if changed:
            with open(modeling_file, 'w', encoding='utf-8') as f:
                f.write(content)


def _create_alias_package(model_path: str, alias_name: str) -> types.ModuleType:
    """创建一个虚拟包模块并注册到 sys.modules，__path__ 指向 model_path。

    这样 transformers 在尝试 `from transformers.models.<alias_name> import ...`
    时能正确找到 model_path 下的子模块。
    """
    pkg = types.ModuleType(alias_name)
    pkg.__path__ = [model_path]
    sys.modules[alias_name] = pkg
    return pkg


def _register_submodule(parent_pkg_name: str, sub_name: str, real_module) -> None:
    """注册子模块别名到 sys.modules，仅当真实模块成功导入时。"""
    if real_module is None:
        return
    full_name = f"{parent_pkg_name}.{sub_name}"
    sys.modules[full_name] = real_module


def register_ernie_modules(model_path: str):
    """
    注册 ernie4_5 / ernie4_5_moe 模块别名到 sys.modules。

    PaddleOCR-VL 的 config.json 中 model_type 引用了 ernie4_5，
    transformers 加载时会尝试 `from transformers.models.ernie4_5.modeling_ernie4_5 import ...`。
    我们把模型目录下的 configuration_paddleocr_vl / modeling_paddleocr_vl 注册为
    对应的 ernie4_5 子模块，让 transformers 能找到自定义实现。

    相比原先在生成的 __init__.py 中写入 sys.modules 赋值：
    - 不再依赖文件导入产生副作用，避免 __init__.py 被意外导入时污染全局状态
    - 直接在代码中构造 types.ModuleType 包对象，设置 __path__，更明确

    Args:
        model_path: 模型目录路径
    """
    if not os.path.exists(model_path):
        return

    # 幂等：如果已经注册过则跳过
    if 'transformers.models.ernie4_5' in sys.modules:
        return

    # 将模型目录临时加入 sys.path 以便导入自定义模块
    sys.path.insert(0, model_path)
    try:
        cfg_mod = None
        model_mod = None
        try:
            import configuration_paddleocr_vl as cfg_mod  # noqa: F401
        except Exception:
            cfg_mod = None
        try:
            import modeling_paddleocr_vl as model_mod  # noqa: F401
        except Exception:
            model_mod = None

        # 注册 ernie4_5
        _create_alias_package(model_path, 'transformers.models.ernie4_5')
        _register_submodule('transformers.models.ernie4_5', 'configuration_ernie4_5', cfg_mod)
        _register_submodule('transformers.models.ernie4_5', 'modeling_ernie4_5', model_mod)

        # 注册 ernie4_5_moe（PaddleOCR-VL 同时被 moe 变体引用）
        _create_alias_package(model_path, 'transformers.models.ernie4_5_moe')
        _register_submodule('transformers.models.ernie4_5_moe', 'configuration_ernie4_5_moe', cfg_mod)
        _register_submodule('transformers.models.ernie4_5_moe', 'modeling_ernie4_5_moe', model_mod)
    finally:
        if model_path in sys.path:
            sys.path.remove(model_path)
