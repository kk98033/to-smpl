# SMPL 獨立推理效能量測

## 哪個版本？

2026-12-09 核對：`fix/mvsp-generic-ik-sync` 的 `c87b78e` 中 `smpl_0901/*.py`
與 2026-11-09 system 交付 tar 對應檔案逐檔相同。GitHub `main` 的 `4b241df`
仍較早；本工具以 `c87b78e` 為基底新增，沒有修改既有求解器、預設 profile 或模型。
「最新整合版」在此特指這個已核對交付基準，不代表任意未合併研究模型。

本 repo 不包含 system 的 `integration/bridge_status.py` 等包裝；其 150 ms
缺失觀測容忍會影響校正等待與有效輸出率，所以獨立核心測試不等於整套服務測試。

## 準備

1. 使用 CUDA PyTorch、相容依賴與原有模型資產；不要以 CPU torch 覆蓋可用 GPU 環境。
2. 外部模型目錄至少要有 `smpl/SMPL_NEUTRAL.pkl`、`best_ckpt.pth.tar`、
   `J_regressor_body25.npy`；`--with-mesh` 另需 `smplx/SMPLX_NEUTRAL.npz`。
3. 準備 Pipeline 輸出的 `pose3d.jsonl`。保留因果順序與時間戳；不要只留下有效幀來提高 FPS。
4. 先確認 GPU 空閒；不要停止別人的工作。背景負載下只能驗證功能，不能當作獨占效能。
5. 依 repo 的 requirements 安裝到獨立環境，或直接使用已具備依賴的環境；不必啟動攝影機、
   MVSP、Fake Sender、Unity、Dashboard 或 Docker。模型與錄影不要提交 Git。

在 repo 根目錄執行（替換外部檔案路徑）：

```bash
python -m smpl_0901.benchmark \
  --input /path/to/pose3d.jsonl \
  --smpl-dir /path/to/assets/smpl \
  --device cuda --warmup-accepted 10 \
  --report outputs/benchmark-core.json
```

測試加上原交付的 SMPL／完整 SMPL-X 預覽產生成本：

```bash
python -m smpl_0901.benchmark \
  --input /path/to/pose3d.jsonl \
  --smpl-dir /path/to/assets/smpl \
  --device cuda --warmup-accepted 10 --with-mesh \
  --report outputs/benchmark-with-mesh.json
```

兩組要用相同 JSONL、axis-map、模型及環境，在 GPU 空閒時依序跑。
重跑時選新的 report 檔名，工具拒絕覆蓋既有結果。可用 `--max-records` 做短功能檢查；
資料不足以產生暖機後有效 fit 時，exit code 2 並回報 measurement_available=false。
不刪除校正或安全閘門；不送 UDP；不寫每幀 fit／mesh 檔。

## 如何解讀

- `initialization_s`：建立 Bridge 及載入模型的時間，與後續輸入處理分開。
- `first_accepted_after_input_s`：從開始處理輸入到首筆成功 fit，包含校正等待。
- `synchronized_process_ms_all_steady_outcomes`：暖機後所有輸入的 Bridge.process 耗時，
  包含 pending／held；CUDA 在每次呼叫前後同步，不把非同步提交誤認成計算完成。
- `internal_fit_elapsed_ms_accepted_only`：Bridge 既有較窄的求解計時；不等於完整 process。
- `synchronized_process_ms_accepted_only`：只看成功 fit 的完整 process，與便宜的 pending
  輸入分開，避免將等待觀測的快速返回誤當成模型速度。
- `offline_accepted_fits_per_s`：暖機後成功 fit 數除以整段暖機後處理牆鐘時間，
  失敗／等待的處理也占時間；不是 `1000 / 某一幀 fit_ms`。
- `all_records`／`steady_records`：分列成功、校正／觀測等待、不安全／保持結果。
- 暖機以成功 fit 數計數，不只是讀入幀數；warmup_accepted=0 表示不排除暖機。
- 這是已錄好關節的無限速離線吞吐，不是影片端到端 FPS，也不是輸入實時 30 Hz 保證。
- `--with-mesh` 只加上 process 內的 mesh 生成；不含 JSON 寫檔、HTTP、瀏覽器渲染。
- 固定 seed=0，記錄輸入 SHA256、核心來源 SHA256、Torch／CUDA／裝置版本。

正式報告應另留硬體與 GPU 背景負載，區分初次啟動、暖機、穩態、有效覆蓋率。
業主 150 幀資料的 CSV 約 15.74 Hz，不可冒稱標準 30 Hz 的端到端驗收片段；
優先用原場域約 30 Hz、9000 幀錄影產出的關節紀錄測試。

## 本機原系統環境示例

若使用既有 chiayu 整合工作站，模型可指向原交付解壓目錄的 `assets/smpl`。
原生 conda 依賴若由 system 的 `runtime/python-deps` 補充，需把該目錄加入 PYTHONPATH，
但不要把 system/modules 的 to-SMPL 放在本 repo 前面，以免測到其他程式版本。
工具報告的 core_source_sha256 可用來核對真正載入的 service.py。
