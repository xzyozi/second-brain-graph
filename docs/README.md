# ドキュメント管理・運用ガイド

本 `docs/` ディレクトリは、プロジェクトの設計仕様書および各種ガイドラインを管理する領域です。

---

## ディレクトリ構造とテンプレート

* **`docs/design/`**: システムの各種設計書（基本設計、詳細設計、データ構造仕様）および運用ガイドラインを格納する主領域
  * `SBOS-BD-002_基本設計書.md`: システム全体アーキテクチャ
  * `SBOS-DD-003_詳細設計書.md`〜`SBOS-DD-007_*.md`: 各モジュール、品質、Issueライフサイクル、永続化の詳細仕様
  * `SBOS-ENV-001_環境構築仕様書.md` / `SBOS-OP-001_運用詳細設計書.md`: 環境構築・運用仕様
  * `SBOS-MULTI-001_複数リポジトリ_差分設計書.md` / `SBOS-PM-005_課題矛盾一覧.md`: 母艦・衛星設計と課題管理
  * `TEMPLATE_*.md`: 基本設計、詳細設計、データ構造仕様の作成テンプレート
  * `README.md`: 設計ドキュメントの命名規則・執筆・更新運用ルール
* **`docs/features/`**: 機能別の利用契約と運用手順
  * [`coder_test_and_github_ci_pr_fixer.md`](features/coder_test_and_github_ci_pr_fixer.md): Coderモデル動作検証仕様・実績（Aider時代の記録）および GitHub CI PR Fixer 設計書
  * [`multi_language_verifiers.md`](features/multi_language_verifiers.md): 多言語対応コード品質・構文検証基盤 (`tools/lang/`, Tree-sitter) 仕様書
  * [`ollama_modelfile_profile_management.md`](features/ollama_modelfile_profile_management.md): GGUF向けQwen ModelfileのCLI入力契約・生成手順
  * [`satellite_ideation_reviewer.md`](features/satellite_ideation_reviewer.md): `agys` によるサテライトコード自律レビュー＆Issue自動起票スキル仕様書
  * [`yaml_configuration_system.md`](features/yaml_configuration_system.md): YAMLベース共通設定基盤仕様書 (`models.yaml`, `prompt.yaml`)
* **履歴・legacy参照（退役済み。現行の実行経路ではない）**:
  * [`features/aider_format_benchmark.md`](features/aider_format_benchmark.md): Aider edit_format 多角的実証ベンチマーク仕様書。対象スクリプトは `legacy/local_llm/tools/` へ退避済み
* **`docs/how-to/`**: 開発・運用の操作手順ガイド
  * [`ollama_gguf_registration.md`](how-to/ollama_gguf_registration.md): 独立GGUFファイルのOllamaローカルモデル登録手順
* **`docs/test/`**: 試験計画・確認項目・実機試験の証跡
  * [`SBOS-TEST-001_agy移行確認試験書.md`](test/SBOS-TEST-001_agy移行確認試験書.md): agy移行のL0〜L5確認項目と再開チェックポイント
* **`docs/adr/`**: アーキテクチャ決定記録 (Architectural Decision Records)
  * [`0001-adopt-agy-backend-and-route-architecture.md`](adr/0001-adopt-agy-backend-and-route-architecture.md): agy バックエンド追加と routes 抽象による移行方針
  * [`0002-agy-availability-quota-and-nightly-worker-guard.md`](adr/0002-agy-availability-quota-and-nightly-worker-guard.md): agy 障害分類・指数バックオフと夜間ワーカー安全中断方針
  * [`0003-edit-guard-and-allowed-new-file-globs.md`](adr/0003-edit-guard-and-allowed-new-file-globs.md): 書き込み境界ガード (edit_guard) と新規ファイル許可 (allowed_new_file_globs)
  * [`0004-agy-external-send-policy-and-satellite-allowlist.md`](adr/0004-agy-external-send-policy-and-satellite-allowlist.md): agy外部送信ポリシーとサテライト許可リスト
  * [`0005-add-kiro-cli-backend-alongside-agy.md`](adr/0005-add-kiro-cli-backend-alongside-agy.md): Kiro CLI バックエンドを agy と並存させて追加する方針（Accepted・実装済み）
* **`docs/analysis/`**: 調査・比較レポート
  * [`kiro-cli-backend-architecture-20261207.html`](analysis/kiro-cli-backend-architecture-20261207.html): kiro-cli バックエンド追加のアーキテクチャ調査レポート（HTML）
* **GitHub Issues SSOT 運用**: タスク仕様・ステータス（`stage:*` ラベル）・優先度は GitHub Issues に一元管理され、サテライト固有の構成は各サテライトの `docs/project.json` に配置されます（旧 `docs/tasks.md` / `docs/issues/` の二元管理は廃止済み）。仕様は [`SBOS-DD-007_Issue壁打ちライフサイクルとJEV検問.md`](design/SBOS-DD-007_Issue壁打ちライフサイクルとJEV検問.md) を参照してください。

---

## ドキュメント運用ルール概要

詳細な命名ルールや参照規約については **`docs/design/README.md`** を参照してください。

1. **命名ルール**: `[PROJECT_PREFIX]-[TYPE_CODE]-[NUMBER]_[TITLE].md` の統一フォーマットを使用
2. **環境依存リンクの禁止**: 特定環境の絶対パス (`file:///...`) を避け、相対パスまたは標準文書名テキストで参照
3. **具象コード非掲載**: プログラムコードを直接貼らず、パラメータ表・事前/事後条件・契約で記述
4. **SSOT原則**: 同一仕様の重複記述を避け、専門の設計書を一元管理正本とする
