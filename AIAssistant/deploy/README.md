# Triển khai AIAssistant trên một máy Windows

Hồ sơ desktop đặt Qt, AIAssistant, LiteLLM, hai tiến trình llama.cpp và vLLM trên cùng máy. MCP và A2A dùng ứng dụng FastAPI hiện có. Mã tích hợp nằm trong `AIAssistant`. Gói cài và trọng số nằm trong `Models` ngoài Git. Không cần máy chủ GPU từ xa.

## Phạm vi triển khai P0–P9

| Bước | Thành phần chịu trách nhiệm | Cách đối chiếu |
|---|---|---|
| P0 | [So sánh đường xử lý cũ và mới](benchmark_cpu.py) | Cùng máy, cùng GGUF, 30 mẫu mỗi bên |
| P1 | [Bản cài Windows](Install-LocalAI.ps1) và [tiến trình quản lý](local_stack.py) | Hash, bộ nhớ, cổng, trạng thái sẵn sàng và giới hạn khởi động lại |
| P2 | [LiteLLM](../config/litellm.yaml) và hai tiến trình llama.cpp CPU | `--probe` và `--probe-small` |
| P3 | [Bản cài GPU](Install-LocalGPU.ps1) và [vLLM](vllm.compose.yaml) | `--qualify-gpu` trên GPU của máy đích |
| P4 | [Chọn GPU](gpu_runtime.py) và [gửi yêu cầu](../src/ai_assistant/llm/local_gateway.py) | `--check-routing` gồm cả khi mất GPU |
| P5 | [Kiểm tra Vision](probe_routing.py) | Ảnh đơn trên hai engine, ảnh đính kèm mã hóa qua API ứng dụng |
| P6 | [Kiểm tra MCP](probe_protocols.py) | Xác thực, danh sách công cụ, quyền đọc, truy xuất cục bộ |
| P7 | [A2A](../src/ai_assistant/adapters/a2a_router.py) và [tác vụ](../src/ai_assistant/application/tasks.py) | Gửi lại, từ chối xung đột, kiểm tra kết quả |
| P8 | [Tình trạng hệ thống](../src/ai_assistant/adapters/http/health_routes.py) | `/readyz`, `/health` và bộ đếm trên `/metrics` |
| P9 | [Tải đồng thời](load_cpu.py), phục hồi, Qt và [đánh giá phát hành](../evals/README.md#release-evaluation) | Đối chiếu số đo bên dưới. Các bài thử trên máy phát triển chỉ là một phần của nghiệm thu phát hành. |

## Cài đặt

Chạy trong `AIAssistant` bằng PowerShell 7.2 trở lên, Python 3.11 x64 và uv. Quá trình cài cần mạng. Môi trường ứng dụng và môi trường proxy tách biệt. Lần chạy sau dùng tệp cục bộ.

```powershell
pwsh -NoProfile -File .\deploy\Install-LocalAI.ps1
$python = (Resolve-Path .\Models\.local-runtime\app\Scripts\python.exe).Path
& $python .\deploy\local_stack.py --probe
& $python .\deploy\local_stack.py --probe --probe-small
```

Trình cài dùng [requirements.lock](../requirements.lock), [gateway-win.lock](gateway-win.lock), [danh mục GGUF](../config/models.toml) và SHA-256 của llama.cpp b13802, SmolVLM, projector và embedding đa ngôn ngữ E5. Nếu tệp hiện hữu sai hash, dừng để kiểm tra nguồn. Không tự ghi đè. Giữ quyền ghi thư mục triển khai cho tài khoản chạy ứng dụng và quản trị viên.

| Thành phần | Cổng loopback | Chức năng |
|---|---:|---|
| AIAssistant | 8080 mặc định | Chat, agent, RAG, MCP và A2A |
| LiteLLM | 4400 | API tương thích OpenAI, ánh xạ bí danh trong [litellm.yaml](../config/litellm.yaml) |
| llama.cpp text | 4401 | Qwen3 8B hoặc Qwen2.5 3B, chat và JSON Schema |
| llama.cpp Vision | 4402 | SmolVLM 500M với projector riêng |
| vLLM | 4403 | Docker Desktop Linux, WSL2 và GPU NVIDIA số 0, chỉ chạy khi đủ điều kiện |

Ngưỡng khởi động đề xuất cho RAM khả dụng là 9.216 MiB cho 8B, 6.144 MiB cho 3B. Dưới mức này launcher dừng trước khi tải model. Cả hai dùng `-ngl 0`, không offload projector, 8.192 token và một slot mỗi engine.

Trước khi gọi LiteLLM, [bộ xử lý Vision](../src/ai_assistant/llm/local_gateway.py) chỉ nhận ảnh đính kèm dưới dạng dữ liệu inline, tối đa 8 ảnh và tổng chuỗi URI tối đa 8 MiB. Bộ giải mã kiểm tra định dạng PNG, JPEG, GIF, WebP hoặc BMP khớp khai báo, giới hạn mỗi ảnh ở 16.777.216 pixel. Ảnh được chỉnh hướng theo EXIF, thu nhỏ vừa khung 512 × 512, bỏ metadata và mã hóa lại thành PNG RGB. Nếu phải chuyển sang CPU, hai engine nhận cùng dữ liệu ảnh đã xử lý. Ảnh động chỉ dùng khung đầu. Luồng lập kế hoạch dùng schema văn bản riêng. Kích thước ảnh này phù hợp cho giao diện xem trước, cần đánh giá riêng nếu muốn đọc chi tiết nhỏ.

## Chạy cùng Qt

Đóng phiên Viewer cũ sau khi lưu công việc và để cổng ứng dụng rảnh. Từ thư mục gốc của dự án đã cài xong, mở bản Release trên máy này bằng PowerShell. Giữ cửa sổ launcher mở trong suốt phiên làm việc.

```powershell
& .\AIAssistant\Models\.local-runtime\app\Scripts\python.exe .\AIAssistant\deploy\local_stack.py --qt .\build\Release\3D-Reconstruction.exe
```

Nếu đang ở `AIAssistant`, có thể chỉ định bản khác bằng biến `QT_VIEWER_EXE`. Giữ nguyên khóa lưu trữ do ứng dụng quản lý. Launcher không khởi động lại phiên Qt đang chạy.

```powershell
$env:QT_VIEWER_EXE = (Resolve-Path ..\build\Release\3D-Reconstruction.exe).Path
& $python .\deploy\local_stack.py --qt $env:QT_VIEWER_EXE
```

Qt kế thừa môi trường và tạo token cho tiến trình Python theo hợp đồng của ứng dụng. Qt dùng chung token phiên cho bốn vai trò ứng dụng. Giữ token này trong tiến trình Qt và server con. Nếu Qt dùng đường dẫn trình thông dịch cố định, chọn Python của `Models\.local-runtime\app`. Kiểm tra `GET /health` cho thấy `platform.local_inference` và `platform.mcp_mounted`. Trong chế độ `--qt`, server theo dõi tệp phiên riêng do launcher giữ mở. Sau khi Viewer và launcher thoát, server yêu cầu Uvicorn đóng bình thường. Chờ cổng 8080 được giải phóng trước khi mở lại.

Khi chạy độc lập, nạp `AI_AGENT_TOKEN`, `AI_STORAGE_KEY`, `AI_ADMIN_TOKEN`, `AI_A2A_TOKEN` và `AI_MCP_TOKEN` từ kho bí mật của tiến trình rồi chạy `& $python .\deploy\local_stack.py`. Các token MCP/A2A bị thiếu được tạo ngẫu nhiên trong phiên và không in ra. Dùng token riêng cho khách tích hợp độc lập. Gateway, llama.cpp và vLLM dùng ba khóa riêng, sinh mới mỗi phiên. Không đặt bí mật trong lệnh, YAML hoặc kho mã.

- `/mcp/` dùng Streamable HTTP và bearer. Phiên desktop từ chối peer ngoài loopback kể cả khi có token. Công cụ đi qua chính sách quyền và phê duyệt của AIAssistant.
- A2A công bố `/.well-known/agent.json`. Dùng header `A2A-Version: 0.3` và `message.messageId` ổn định khi gửi lại `POST /message:send`. Có thể dùng `metadata.idempotency_key` khi thiếu message ID. Cùng tenant và cùng nội dung nhận lại tác vụ đã lưu. Đổi nội dung với cùng khóa bị từ chối. Bảo đảm này có phạm vi một tiến trình desktop và thời gian lưu tác vụ. Khi thiếu cả hai khóa, mỗi lần gửi là một yêu cầu mới.
- Duy trì đường phê duyệt, ID tương quan và xác nhận hành động UI hiện có. Không gửi lại lệnh điều khiển 3D sau khi mất kết nối. Tra cứu trạng thái tác vụ trước khi tiếp tục.
- Hồ sơ ép suy luận cục bộ, tắt Slack và Telegram. Kiểm tra cấu hình mạng của những công cụ ngoài mô hình và nơi nhận telemetry theo chính sách của máy.

## Bật vLLM có điều kiện

Cần Docker Desktop đang chạy Linux containers, GPU có thể truy cập qua WSL2 và ổ chứa dự án còn chỗ cho wheel, thư viện giải nén và model. Trình cài tạo image cơ sở riêng, đặt thư viện CUDA trong `Models/.local-runtime/vllm-0.36.0` và tải Qwen3.5‑0.8B theo revision cố định. Kiểm tra [hướng dẫn GPU của vLLM](https://docs.vllm.ai/en/latest/getting_started/installation/gpu/) và [model card](https://huggingface.co/Qwen/Qwen3.5-0.8B) khi nâng phiên bản. Không thay tag, khóa phụ thuộc hoặc trọng số mà bỏ qua bước đo lại.

```powershell
pwsh -NoProfile -File .\deploy\Install-LocalGPU.ps1
& $python .\deploy\local_stack.py --qualify-gpu
& $python .\deploy\local_stack.py --check-routing
```

Trình cài tạo ba volume Docker trên cùng máy. `qt-ai-site-<hash>` giữ các tệp thư viện nhỏ để giảm số lần đọc qua WSL2. `qt-ai-kernels-<hash>` và `qt-ai-triton-<hash>` giữ kết quả biên dịch CUDA. Phần đuôi là 12 ký tự đầu của SHA-256 tệp [vllm-linux.lock](vllm-linux.lock). Không dọn volume trong lúc chạy. Lần đo đầu cho phép tối đa 24 phút để nạp thư viện và biên dịch kernel. Khi vận hành, giới hạn khởi động vLLM là 360 giây. CPU phục vụ ngay cả khi Docker tắt hoặc cổng 4403 đang bận.

Đo khi Viewer rảnh. Bài đo kiểm tra cùng loại yêu cầu qua hai bí danh LiteLLM, một lượt làm nóng và 20 lượt đo. Mỗi tác vụ cần phản hồi đúng và p95 GPU thấp hơn CPU. Kết quả ghi tại `Models/gpu/qwen35-08b/qualification.json`. Bộ thử tổng hợp xác định điều kiện định tuyến ban đầu. Trước khi phát hành cần thêm dữ liệu thực của dự án, đặc biệt cho chất lượng tiếng Việt, RAG và ảnh 3D.

Khi chưa có bằng chứng hợp lệ, CPU xử lý mọi yêu cầu. Launcher kiểm tra GPU, hash model, cấu hình phục vụ, bản cài và khóa phụ thuộc. Nó tính lại p95 từ từng cặp mẫu CPU và GPU. Chọn hồ sơ có mức dùng VRAM lớn nhất còn vừa bộ nhớ và đáp ứng loại yêu cầu cùng giới hạn token đầu ra. Lần gọi đánh thức GPU vẫn chạy trên CPU. Chỉ chuyển khi vLLM trả đúng tên model, dữ liệu mới dưới 4 giây và còn phần VRAM dự phòng cho Viewer. Khi thiếu VRAM, ngừng nhận yêu cầu GPU. Chỉ dừng container đã sẵn sàng sau khi số yêu cầu chạy và chờ đều về 0. Mất tín hiệu đo hoặc GPU không sẵn sàng sẽ giữ bộ xử lý CPU.

Lệnh `--check-routing` dùng một dự án Compose tạm và dữ liệu riêng. Bài thử kiểm tra yêu cầu đầu trên CPU, bật vLLM theo nhu cầu, xác nhận tuyến tại ứng dụng, chờ hàng đợi trống rồi chủ động ngắt container thử. Sau đó kiểm tra chuyển về CPU và chạy lại các kiểm thử tích hợp. Không chạy lệnh này đồng thời với một phiên Viewer đang phục vụ.

Nếu GPU lỗi tạm thời trước khi phát dữ liệu, thử CPU đúng một lần và chờ 60 giây trước lần chọn GPU tiếp theo. Giữ ảnh khi chuyển sang CPU. Không phát lại luồng đã trả dữ liệu, không thử lại lỗi xác thực hay đổi tuyến khi công cụ đã thực thi.

## Vận hành và hoàn tác

1. Chạy `--probe` để kiểm tra text, SSE, JSON, hai ảnh, embedding, truy xuất MCP, A2A, readiness và API chat trên corpus tạm. Bài kiểm tra chứng minh hợp đồng HTTP. Nghiệm thu Viewer cần chạy Qt thật với dữ liệu thử, kiểm tra thao tác mở ảnh, bắt đầu tái tạo, phê duyệt và xác nhận duy nhất.
2. Đọc `/readyz` và trường `reasons`. Nếu báo `gateway_unavailable`, kiểm tra cổng 4400–4402, hash model và bộ nhớ. Nếu báo `rag_index_empty`, kiểm tra tài liệu và mô hình embedding. Nếu báo `mcp_unavailable`, kiểm tra token và cấu hình mount.
3. Với quan sát đã bật, dùng quyền quản trị để đọc `/metrics`. Theo dõi `increase(agent_local_inference_events_total{event="gpu_fallback"}[5m])` và lỗi từng tuyến. Chưa có mẫu được hiển thị là N/A. Không lưu prompt, ảnh hoặc khóa vào nhãn. Đối chiếu trace của agent với ID tác vụ khi xem lại thao tác Qt.
4. Launcher thử khởi động lại mỗi dịch vụ CPU hoặc proxy bị thoát tối đa hai lần trong phiên. Nó không chiếm cổng đang được sử dụng. Kiểm tra tình trạng ứng dụng sau khi phục hồi. Khi mất điện hoặc launcher bị kết thúc cưỡng bức, đối chiếu tên dự án Docker và PID trước khi xử lý tiến trình còn lại.
5. Để tắt GPU, dừng phiên sau khi tác vụ kết thúc, lưu riêng tệp qualification khỏi thư mục model và chạy lại. Để hoàn tác toàn bộ, đóng Viewer, dừng launcher bằng Ctrl+C và mở Qt qua lối cũ. Không xóa dữ liệu, khóa lưu trữ hoặc chỉ mục cá nhân. Không chạy hai launcher trên cùng bộ cổng.
6. Trước khi phát hành, chạy [các cổng Python](../../Docs/agents/python.md#aiassistant) và [đánh giá ứng viên](../evals/README.md#release-evaluation). Lưu capture thật, ngân sách p95, kết quả judge, thử tải, thời gian phục hồi và bằng chứng thao tác UI. Báo cáo riêng cho CPU và GPU.

### Cảnh báo phụ thuộc

Lần kiểm tra ngày 30/12/2026 của môi trường LiteLLM không báo lỗ hổng đã biết. Kiểm tra riêng khóa GPU báo [CVE-2026-137940 của Pillow 13.0.0](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) về phép chia và chia dư trong `ImageMath`. Mã Python trong `src/ai_assistant` và `deploy` không gọi trực tiếp API này. [Chính sách kiểm tra hiện tại](../scripts/dependency_audit.py) có ngoại lệ cho cảnh báo đó. Kiểm tra lại các thư viện xử lý ảnh và bản vá trước khi phát hành. Nếu thay đổi khóa GPU, cập nhật tên image và volume theo hash mới, cài lại và chạy lại hai bước hiệu chuẩn cùng kiểm tra định tuyến.

## Đo độ trễ và khởi động lại

Khi máy rảnh, chạy từng lệnh riêng, để cổng 4400–4403 trống. Lệnh đầu dùng Python 3.11 có `llama-cpp-python` để đo đường suy luận cũ. Lệnh thứ hai chỉ dừng và khởi động lại tiến trình do chính bài thử tạo.

```powershell
python .\deploy\benchmark_cpu.py --samples 30
& $python .\deploy\local_stack.py --check-recovery
```

Hai lượt đo text dùng cùng GGUF 8B, bốn luồng, ngữ cảnh 8.192 token và cùng yêu cầu. Bỏ mẫu làm nóng đầu tiên. Đọc `Models/.local-runtime/benchmark-comparison.json` để xem từng mẫu, trung vị và p95. Mục tiêu cho phép p95 tăng tối đa 10% và từng dịch vụ sẵn sàng lại trong 60 giây. Bài đo chỉ phản ánh chat ngắn trên một máy. Số liệu này không đánh giá chất lượng tác vụ, độ trễ khi có nhiều người dùng hay thời gian tái tạo 3D.

### Số đo trên máy phát triển ngày 30/12/2026

| Đường xử lý | Số mẫu | Trung vị | p95 |
|---|---:|---:|---:|
| llama-cpp-python 0.3.34, có tác vụ song song | 30 | 2.427 ms | 2.948 ms |
| LiteLLM 1.115.1 và llama-server b13802, có tác vụ song song | 30 | 1.240 ms | 1.629 ms |
| llama-cpp-python 0.3.34, đo riêng | 30 | 1.442 ms | 1.790 ms |
| LiteLLM 1.115.1 và llama-server b13802, đo riêng | 30 | 836 ms | 995 ms |

Hai backend dùng runtime và thiết lập suy luận khác nhau. Trong lần đầu, máy còn chạy kiểm thử mutation và cài thư viện CUDA. Lần thứ hai chạy riêng sau khi các kiểm tra kia đã dừng. Cả hai lần đều đạt ngưỡng. Tỉ lệ p95 khi đo riêng là 995,38 / 1.789,51 = 0,556. Đây là kết quả của toàn bộ đường xử lý chat ngắn, không tách riêng chi phí proxy.

Thời gian từ lúc dừng đến khi sẵn sàng trong lần đầu lần lượt là 16,19 giây cho text, 3,52 giây cho Vision và 41,06 giây cho LiteLLM. Lần kiểm tra lại trên bản cuối đạt 9,25 giây, 1,38 giây và 25,28 giây theo cùng thứ tự. Ba cổng đều trả HTTP 401 cho yêu cầu chat không có khóa. Mục tiêu 60 giây áp dụng cho từng dịch vụ CPU và gateway, không bao gồm thời gian khởi động vLLM.

### Tải đồng thời trên CPU

Chạy riêng từ thư mục `AIAssistant` khi Viewer không phục vụ. Ví dụ dưới kiểm tra 300 giây, sau khi đã làm nóng bốn loại yêu cầu. Có thể truyền thời lượng từ 30 đến 86.400 giây.

```powershell
& $python .\deploy\local_stack.py --check-load 300
Get-Content .\Models\.local-runtime\cpu-load.json -Raw | ConvertFrom-Json
```

Ba máy khách trên loopback gửi tối đa một yêu cầu mỗi giây mỗi khách và luôn chờ lượt trước hoàn tất. Khách thứ nhất luân phiên chat và streaming. Hai khách còn lại chạy JSON và Vision. Bài thử chỉ gọi hai engine CPU qua LiteLLM. Lỗi giao thức, sai nội dung, thiếu loại yêu cầu hoặc dịch vụ không sẵn sàng khi kết thúc đều khiến lệnh thất bại. Báo cáo chỉ chứa số liệu, tên loại yêu cầu và loại lỗi.

Lần chạy 300 giây với Qwen3‑8B và SmolVLM ngày 30/12/2026 có 454 phản hồi đúng, 0 lỗi. Các dịch vụ sẵn sàng sau thử tải.

| Yêu cầu | Số mẫu | p50 | p95 | p99 |
|---|---:|---:|---:|---:|
| Chat ngắn | 42 | 3.469 ms | 4.672 ms | 6.594 ms |
| Streaming đến khi kết thúc | 41 | 3.515 ms | 3.938 ms | 5.578 ms |
| JSON lập kế hoạch | 83 | 3.500 ms | 4.344 ms | 5.969 ms |
| Ảnh | 288 | 859 ms | 1.078 ms | 1.375 ms |

Đỉnh RSS theo mẫu khoảng 5 giây một lần là 518 MiB cho gateway, 8.920 MiB cho text và 899 MiB cho Vision. Bộ nhớ dùng chung có thể được tính vào nhiều tiến trình.

Sau khi bổ sung kiểm tra định dạng và chuẩn hóa ảnh, chạy `& $python .\deploy\local_stack.py --check-load 1800` riêng với cùng hai model. Ngày 30/12/2026, cả 2.641 phản hồi đều đúng, 0 lỗi. Bài thử chờ các yêu cầu còn đang xử lý khi hết 30 phút rồi mới cộng tổng và kiểm tra lại trạng thái sẵn sàng. Cả ba dịch vụ đều sẵn sàng.

| Yêu cầu | Số mẫu | p50 | p95 | p99 |
|---|---:|---:|---:|---:|
| Chat ngắn | 238 | 3.625 ms | 5.328 ms | 6.469 ms |
| Streaming đến khi kết thúc | 238 | 3.594 ms | 4.782 ms | 5.719 ms |
| JSON lập kế hoạch | 475 | 3.625 ms | 4.969 ms | 6.469 ms |
| Ảnh | 1.690 | 953 ms | 1.297 ms | 1.765 ms |

Trong 355 lần lấy mẫu, đỉnh RSS lần lượt là 562, 8.926 và 905 MiB cho gateway, text và Vision. Mẫu cuối lần lượt là 520, 7.774 và 565 MiB. Độ trễ p95 của các nhóm đều cao hơn lần 5 phút. Hai lần khác thời lượng và phiên chạy nên chưa tách được chi phí xử lý ảnh. Các số đo này chỉ áp dụng cho ba máy khách thử đồng thời trên CPU. Chưa đo độ ổn định qua nhiều giờ hoặc khi Viewer tái tạo 3D cùng lúc.

### Hiệu chuẩn NVIDIA RTX 3050 Laptop 6 GiB

Ngày 30/12/2026, vLLM 0.36.0 với Qwen3.5‑0.8B mất 652,28 giây đến khi xác thực thành công lần đầu. Lần gọi theo nhu cầu sau đó mất 216,06 giây từ lúc có yêu cầu đến khi bộ định tuyến nhận GPU. Ngưỡng tài nguyên trên máy này là 3.687 MiB cộng 1.024 MiB cho Viewer. Chỉ bắt đầu khi tải GPU dưới 70% và chỉ nhận yêu cầu khi tải dưới 85%.

| Yêu cầu tổng hợp, 20 mẫu mỗi tuyến | CPU p95 | GPU p95 | Tuyến khi GPU sẵn sàng và giới hạn đầu ra từ 64 token |
|---|---:|---:|---|
| Trả lời ngắn | 640 ms | 562 ms | vLLM |
| JSON chọn giữa hai hành động giả lập | 3.437 ms | 2.078 ms | vLLM |
| Nhận biết ảnh đỏ hoặc xanh dương | 203 ms | 453 ms | llama.cpp |

Cả hai backend đều trả đúng các mẫu. Đây là phép đo trên dữ liệu lặp lại, khác với bài so sánh 30 mẫu ở trên. Ảnh đơn đã được gửi qua cả hai engine. Hồ sơ này giữ Vision trên CPU vì nhanh hơn. Nhiều ảnh trong cùng yêu cầu luôn đi qua CPU. Quyết định chọn hành động và phê duyệt của Qt vẫn thuộc AIAssistant. Thử nghiệm JSON không thực hiện thao tác 3D và không cho phép model tự cấp quyền.

### Bằng chứng tích hợp trên cùng máy

Lần chạy lại `--check-routing` ngày 30/12/2026 sau khi bổ sung kiểm tra ảnh kết thúc với mã 0 và 69 dòng `PASS`. Con số này có các bước lặp lại, gồm cả yêu cầu giữ tải trong khi E5 tạo chỉ mục. Từ lúc yêu cầu đánh thức GPU đến khi bộ định tuyến có thể sử dụng GPU mất 196,09 giây, so với 222,02 giây ở lượt trước.

| Giai đoạn | Kết quả quan sát |
|---|---|
| Khởi động | Lượt đầu dùng CPU. vLLM từ chối chat không khóa bằng HTTP 401. Sau khi sẵn sàng, GPU trả văn bản, JSON theo schema và dữ liệu streaming. |
| So sánh Vision | Cùng hai ảnh đỏ và xanh qua bộ chuẩn hóa được gửi lần lượt tới từng bí danh qua LiteLLM. Cả hai engine nhận diện đúng cả hai màu. Phép so sánh này chọn đích trực tiếp và giữ nguyên chính sách tự động của ứng dụng. |
| Qua ứng dụng | Bộ đếm ghi 2 lượt văn bản GPU, 2 lượt văn bản CPU và 1 lượt Vision CPU. Không phát sinh chuyển dự phòng ngầm. A2A hoàn tất tác vụ có kết quả và trả lại cùng kết quả khi gửi trùng. |
| Mất GPU | Chờ cả hai hàng đợi về 0. Sau khi chọn GPU, bài thử dừng riêng tiến trình suy luận của nó. Lỗi kết nối tại LiteLLM ở bước này là lỗi chủ động tạo. CPU nhận lại đúng một lượt trước khi có dữ liệu ra. Yêu cầu kế tiếp dùng CPU. |
| Sau sự cố | Chạy lại trong thư mục dữ liệu mới. Bộ đếm ứng dụng ghi 4 lượt văn bản CPU và 1 lượt Vision CPU. Đã kiểm tra lại streaming, JSON, ảnh đỏ và xanh, A2A, MCP, truy xuất E5 và BM25, ảnh đính kèm đã mã hóa và luồng Qt. |
| Thu hồi tài nguyên | Sau khi launcher thoát, cả bốn cổng 4400–4403 đều không còn lắng nghe và dự án Compose thử đã được gỡ. |

Một lượt `--probe --probe-small` riêng dùng Qwen2.5‑3B và SmolVLM trên CPU cũng trả mã 0. Trong 21 bước xác nhận của ứng dụng có kiểm tra MCP, RAG, A2A, hai yêu cầu Qt với mã xác nhận khác nhau và ảnh đính kèm. Lệnh này giới hạn RAM đầu vào của bộ chọn model để thử nhánh 3B trên máy hiện tại. Nó không mô phỏng áp lực RAM của toàn hệ điều hành.

Các phép thử giao thức dùng ứng dụng ASGI thật qua `TestClient`, dữ liệu tổng hợp và phía Qt mô phỏng. Chúng xác nhận thứ tự yêu cầu mở ảnh, bắt đầu tái tạo, từ chối xác nhận cũ và dừng sau khi hủy.

### Độ chính xác của từng bước xử lý yêu cầu

Ngày 30/12/2026, một phép đo cục bộ gọi [bộ đánh giá của dự án](../evals/run_model_in_loop_eval.py) bằng `LocalGateway`. Lượt đầu dùng Qwen3‑8B trên CPU. Lượt thứ hai dùng cùng CPU và hồ sơ GPU Qwen3.5‑0.8B đã sẵn sàng. Mỗi lượt lần lượt chạy `evaluate_router`, `run_golden` với `freshness_run` rồi `run_golden` với `planner_run`. Không gửi câu hỏi ra mạng, không thực thi lệnh trên màn hình và không có chuyển dự phòng. Số liệu sau không bao gồm thời gian khởi động vLLM.

| Bước | Chỉ CPU | Tự động |
|---|---|---|
| Biên dịch yêu cầu thành hành động | 31/32, gọi model CPU 1 lần | 31/32, gọi model GPU 1 lần |
| Quyết định có cần thông tin web mới | 16/16, 16 lượt CPU | 16/16, 16 lượt CPU vì giới hạn đầu ra 8 token |
| Phân loại trực tiếp bằng model | 32/32, p95 10,312 giây | 31/32, 32 lượt GPU, p95 3,687 giây |

Hai lượt có đủ dữ liệu chấm điểm model và đều đạt [ngưỡng hiện hành](../Docs/SCORECARD.md) cho độ phủ 90%, độ chính xác tổng 90%, từng nhóm ngôn ngữ và loại câu 75%, quyết định tìm thông tin mới 90%. Nhóm `en:direct` trên GPU đạt đúng 3/4. Model đã chọn truy xuất tài liệu cho câu hỏi khái niệm `en_011`. Bộ biên dịch xử lý đúng câu đó theo quy tắc có sẵn.

Cả hai lượt biên dịch đều yêu cầu làm rõ câu `vn_007` về màn hình cài đặt AI. [Danh mục thao tác Qt](../../Config/agent_action_manifest.json) chưa có lệnh cho màn hình này. Lệnh mở cài đặt chung thuộc một chức năng khác. Giữ nguyên yêu cầu khớp đúng hành động trước khi giao cho Qt. Đây là kiểm tra phân luồng trên bộ câu hỏi cố định. Chưa thể dùng kết quả này để kết luận độ chính xác câu trả lời RAG hoặc khả năng hiểu ảnh 3D.

### Tái tạo 3D trong Qt Release

Ngày 30/12/2026, một chương trình kiểm thử tạm dùng cửa sổ chính và các plugin Qt Release vừa biên dịch, chạy ẩn trên Windows qua `--qt`. Phiên này dùng tài khoản thử, thư mục dữ liệu riêng và bản sao 16 ảnh `templeSparseRing` không có cache PLY. Chỉ bản sao manifest của phiên thử trỏ đến bộ ảnh đó. Cấu hình mẫu của người dùng được giữ nguyên. CTest Release đạt 8/8 bài về tích hợp Qt và 3/3 bài về tái tạo, lần lượt trong 22,04 giây và 120,78 giây.

1. Chờ `/readyz` trả 200. Kiểm tra `/health` báo `ok`, 2.822 đoạn RAG, MCP và A2A hoạt động.
2. Gửi “Giúp tôi tải ảnh chụp và tái tạo 3d.” qua dịch vụ agent của Qt. Qt xác nhận `reconstruction.load_images` với 16 ảnh và `reconstruction.start_reconstruction` bằng hai mã riêng. Tác vụ chạy đúng một lần và hoàn thành sau khoảng 288 giây tính từ khi bắt đầu tái tạo.
3. Đối chiếu 999.708 điểm có màu với kết quả của worker, kiểm tra ảnh từ bộ đệm hình của Viewer và đọc tiêu đề lưới PLY có 3.103.943 đỉnh, 6.269.745 mặt. Vòng lặp Qt thoát với mã 0 và máy chủ con đóng bình thường.

Luồng yêu cầu rõ ràng này được phân giải theo danh mục hành động Qt. Không có lượt suy luận model trong phiên tái tạo. Chất lượng suy luận và chất lượng hình học cần được đánh giá riêng. Trước khi phát hành, kiểm tra tải dài hạn và chạy [quy trình đánh giá độc lập](../evals/README.md#release-evaluation) trên dữ liệu đại diện.
