# CONTEXT.md - 用語集 ＆ ドメインコンテキスト定義

本ドキュメントは、Second Brain Graph (SBOS) プロジェクト全体で使用される用語、概念、およびコンテキストの SSOT（Single Source of Truth）です。

---

## 1. コア用語集 (Glossary)

### agy
- **定義**: Google Antigravity CLI の実行可能バイナリ (`agy` / `agy.exe`)、またはその CLI プロセスインターフェース。
- **役割**:
  1. **テキスト応答器**: `spec_draft`, `test_feedback`, `code_review`, `failure_analysis` などの推論インテントにおいて、空の一時ディレクトリを cwd として副作用なく高速にプロンプト応答・JSON応答を生成する (`tools/backends/agy_client.py:run_agy_text`)。
  2. **コード編集器**: `code_node` (`code_edit` / `aider_edit`) において、サテライトの作業ツリーに入り非対話的かつ自律的にコード編集・新規作成を実行する (`tools/backends/agy_runner.py:run_agy_edit`)。

### kiro
- **定義**: Kiro CLI の実行可能バイナリ (`kiro-cli`)、またはその CLI プロセスインターフェース。`agy` と並存する第2のバックエンド（ADR 0005。実装済み）。
- **役割**: agy と同じ 2 役を担う。`kiro-cli chat --v3 --no-interactive --agent <専用agent>` を起動し、プロンプトは標準入力で渡す。権限は専用 agent で制限する（`--trust-tools` だけでは、ユーザーのグローバル権限が許可済みのツールを拒否できないため）。
  1. **テキスト応答器**: 空の一時ディレクトリを cwd とし、専用 agent `sbos-text`（ツールなし）で応答だけを得る。
  2. **コード編集器**: サテライトの作業ツリーで、専用 agent `sbos-edit`（ファイルの読み書きのみ。シェル・web・subagent は拒否）で編集する。
- **補足**: `agy` の障害時に自動で切り替わることはない。切り替えは `routes` の向き先を変える人の操作で行う。モデルは `profile.model` を `--model` に渡し、`config/models.yaml` の `kiro_default` は Haiku（`claude-haiku-5.5`）。Kiro IDE や Kiro のスキル・steering とは別物で、ここでは CLI プロセスだけを指す。

### agys
- **定義**: Antigravity Skills (または Antigravity System 内蔵のスキル群)。
- **補足**: `agy`（CLIバイナリ本体）と混同しないこと。本プロジェクトでは、コード自動生成やレビュー巡回を担う専用スキル（例: `.gemini/skills/satellite-ideation-reviewer/`, `.agents/skills/issue-refinement/`）を指す際に用いられる。

### backend
- **定義**: LLM 推論またはコード編集を実行するエンジンの種別・実行基盤。
- **種別**:
  - `agy`: Antigravity CLI バックエンド。GPU リースを必要とせず外部モデルへ接続。
  - `kiro`: Kiro CLI バックエンド（ADR 0005。実装済み）。GPU リースを必要とせず外部モデルへ接続。agy と同じ外部送信ポリシーを適用する。
  - `ollama`: ローカル GPU 上で動作する Ollama サーバー。JEV 判定（`qwen2.5:0.5b`）などで常駐。
  - `llama_server`: `llama-server` 互換のローカル推論バックエンド。

### route
- **定義**: `config/models.yaml` の `routes` マッピングテーブル。
- **役割**: 各ノードの実行インテント（`spec_draft`, `code_review`, `code_edit` 等）が、どの `profile` を使用して実行されるかを一元決定する。ロールバック時は routes の向き先を変更するだけで即座に切り戻し可能。

### profile
- **定義**: `config/models.yaml` の `profiles` セクションで定義される実行構成。
- **項目**: `backend`, `model`, `timeout`, `context_window`, `temperature` などの接続・パラメータ仕様を定義する。

### satellite (サテライト / 衛星)
- **定義**: 母艦から独立して開発・運用される個別プロダクトのリポジトリ（`projects/<name>/` 配下、または外部リポジトリ）。
- **特徴**:
  - 自身で独立した Git リポジトリ（`.git`）を持つ。
  - プロダクトコード（`src/`, `tests/` 等）および構成定義（`docs/project.json`）を保持する。タスク・仕様・ステータスの正本は GitHub Issues（`stage:*` ラベル）に一元化されており、旧 `docs/tasks.md` / `docs/issues/*.md` は廃止済み（Epic #179）。

### mother (母艦)
- **定義**: `second-brain-graph` リポジトリ本体。
- **役割**: サテライト台帳（`metadata/.project-registry.json`）、全体のタスクスコアリング、夜間バッチワーカー、品質ゲート、JEV 判定エンジンを中央集約管理する。
- **保護**: `tools/core/edit_guard.py` により、コード編集エンジンが母艦領域を直接編集することは厳格に遮断・保護される（`MotherRepositoryProtectionError`）。

### coder
- **定義**: LangGraph オーケストレーターの `code_node` で動作する自律コーディング役割。
- **エンジン**: `agy` と `kiro` が作業ツリーの差分編集・新規ファイル生成を担う（`kiro` は ADR 0005 で追加。実行先は `routes` が指す profile の `backend` で決まる）。`aider_edit` というintent名や `aider_message` 等の識別子は後方互換のために残っているが、既定の実行先は `config/models.yaml` の `agy_default` である。

### Aider（退役済み・legacy）
- **定義**: 旧ローカルLLM経路で使用していたコード編集CLI。現行runtimeでは使用しない。
- **扱い**: 旧実装・設計資産は `legacy/local_llm/` とタグ `archive/local-llm-20261104` に保存されている。agyへの自動fallbackや併用は行わない。復旧が必要な場合は、資産を復元する別作業として扱う。
- **名称が残る箇所**: `aider_edit`（intent名）、`aider_message`（state項目）、`cleanup_unauthorized_aider_artifacts`（後方互換API名）は、改名による互換性破壊を避けるために維持している。

---

## 2. 状態・ライフサイクル用語

| 用語                     | 説明                                                                                                     |
| :----------------------- | :------------------------------------------------------------------------------------------------------- |
| `stage:ideation`         | 要件定義・アイデア創出・壁打ちフェーズの Issue。自律実装パイプラインには投入されない。                   |
| `stage:ready`            | 壁打ちが完了し、仕様・受け入れ基準が確定した実装準備完了フェーズの Issue。夜間ワーカーの投入対象。       |
| `edit_guard`             | 作業ツリー外や母艦リポジトリ、機密情報ファイルの書き込み・破壊を未然に防止・ロールバックする境界ガード。 |
| `allowed_new_file_globs` | サテライトの `project.json` で定義された、新規ファイルの作成を許可するワイルドカードパターン一覧。       |
