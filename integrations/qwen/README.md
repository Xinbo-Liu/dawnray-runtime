# A local Qwen tool call

Run [demo.py](demo.py) from the repository root in a separate Python 3.12 virtual environment. The demo loads [Qwen2.5-0.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct/tree/7ae557604adf67be50417f59c2c2f167def9a775) on CPU. PyTorch and Transformers are optional and stay outside the runtime package.

```sh
python -m pip install torch==2.7.1 --index-url https://download.pytorch.org/whl/cpu
python -m pip install . transformers==4.57.6
```

Pass a trusted local model directory outside the checkout. If you need the files, download them once. The weights are about 943 MiB.

```sh
hf download Qwen/Qwen2.5-0.5B-Instruct \
  --revision 7ae557604adf67be50417f59c2c2f167def9a775 \
  --include config.json generation_config.json tokenizer.json tokenizer_config.json model.safetensors \
  --local-dir ../qwen
```

Inference runs offline without an API key. The model uses its own tool template and greedy decoding.

```sh
python integrations/qwen/demo.py ../qwen
```

```text
read_check(tests) returned 128 passed. Two deliveries, 1 tool invocation.
```

Use `--check build` or `--check lint` to ask for another result.

The host accepts one `read_check` call for the requested CI check and rejects other output before dispatch. The CI data is simulated. Two independent executors use the same application key and temporary SQLite file. The script checks the result and actual invocation count. Every new script run starts with a fresh journal.

## 本地模型示例

从仓库根目录用独立的 Python 3.12 环境安装核心包和上面的可选依赖。请将模型文件放在项目目录外。模型加载和推理都在本地完成，无需 API 密钥。

脚本只接受一次与请求匹配的只读工具调用，不执行模型生成的代码。两个执行器共用业务标识和临时日志，因此只需读取一次模拟 CI 数据。再次运行脚本会新建日志，每次实验彼此独立。
