"""Use the Linux QA interpreter for native libraries and the release for three pure subpackages."""
import importlib
import sys
from pathlib import Path


def main():
    site = Path(__file__).resolve().parent/'dist'/'文档智能提取'/'runtime'/'Lib'/'site-packages'
    for name in ('pandas.core.tools', 'langchain_core.tools', 'langchain_openai.tools'):
        parent_name = name.rsplit('.', 1)[0]
        parent = importlib.import_module(parent_name)
        # Some parent packages eagerly import tools. Reimport that subtree from
        # the actual release while leaving all native extensions with Linux QA.
        for loaded in tuple(sys.modules):
            if loaded == name or loaded.startswith(name+'.'):
                del sys.modules[loaded]
        if 'tools' in vars(parent):
            delattr(parent, 'tools')
        parent.__path__.insert(0, str(site.joinpath(*parent_name.split('.'))))
        module = importlib.import_module(name)
        if not Path(module.__file__).is_relative_to(site) or not module.__spec__.submodule_search_locations:
            raise RuntimeError(f'没有从发行目录加载子包 {name}')
        if name == 'pandas.core.tools':
            value = importlib.import_module(name+'.datetimes').to_datetime('2026-12-03')
            assert value.day == 3
        elif name == 'langchain_core.tools':
            assert module.BaseTool.__name__ == 'BaseTool'
        else:
            assert callable(module.custom_tool)
        print(f'{name} 发行源码导入通过')


if __name__ == '__main__':
    main()
