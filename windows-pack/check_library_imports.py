"""Use the Linux QA interpreter for native libraries and the release for three pure subpackages."""
import importlib
import sys
from pathlib import Path

from verify import BASE, LIBRARY_TOOLS, SITE, TITLE


def main():
    site = BASE/'dist'/TITLE/SITE
    for package in LIBRARY_TOOLS:
        name = package.replace('/', '.')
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
        elif name == 'langchain_openai.tools':
            assert callable(module.custom_tool)
        else:
            raise RuntimeError(f'缺少依赖子包的导入检查 {name}')
        print(f'{name} 发行源码导入通过')


if __name__ == '__main__':
    main()
