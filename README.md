# pairwise-dynamic-form-rows

## 领域

应用开发

## 主题

动态表单行增删

## 说明

行按稳定标识、序号按位置重排、错误按标识映射。

## 目录

- `web/__init__.py`
- `web/dynamicrows.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_dynamicrows.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
