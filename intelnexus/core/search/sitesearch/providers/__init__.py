"""站内检索后端声明目录。

每个 ``<id>.py`` 导出一个 ``PROVIDER = ProviderSpec(...)``；
``intelnexus.core.search.spec.discover_provider_specs()`` 自动扫描收齐，
不需要在 ``__init__.py`` 维护清单。新增后端 = 在这里加一个文件。
"""
