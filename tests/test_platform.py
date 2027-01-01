"""平台适配层抽象：接口契约与实现完整性。"""

from browser.platform_adapter import PlatformAdapter
from browser.platform_base import PlatformBase


class TestContract:
    def test_adapter_implements_base(self):
        assert issubclass(PlatformAdapter, PlatformBase)

    def test_can_instantiate_with_dummy_deps(self):
        from types import SimpleNamespace

        driver = SimpleNamespace(selectors={}, settings={"scan": {}})
        adapter = PlatformAdapter(driver=driver, db=object())
        assert isinstance(adapter, PlatformBase)
        assert adapter.driver is driver

    def test_all_abstract_methods_implemented(self):
        abstract = {
            name for name in vars(PlatformBase)
            if getattr(getattr(PlatformBase, name, None), "__isabstractmethod__", False)
        }
        assert abstract, "PlatformBase 应声明抽象方法"
        for name in abstract:
            assert callable(getattr(PlatformAdapter, name, None)), f"缺少实现: {name}"
