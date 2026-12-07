# ADR 0005: Kiro CLI バックエンドを agy と並存させて追加する

- **日付**: 2026年12月
- **ステータス**: Proposed（設計のみ。実装・実機確認は後続作業）
- **関連文書**: ADR 0001、ADR 0002、ADR 0004、SBOS-DD-004、SBOS-DD-005
- **調査レポート**: [`docs/analysis/kiro-cli-backend-architecture-20261207.html`](../analysis/kiro-cli-backend-architecture-20261207.html)

## コンテキスト

現行の LLM 処理（planner / reviewer のテキスト応答、coder のコード編集、サテライトレビュー）は、すべて Google Antigravity CLI（`agy`）を外部プロセスとして起動して実行している。agy の起動は `tools/backends/agy_client.py` の `_run_agy()` に集約されており、`config/models.yaml` の `profiles.<name>.backend` と `routes` で向き先を切り替える構造になっている（ADR 0001）。

agy が使えない環境（未導入、認証・クォータの枯渇）でも、同じ母艦を動かせるようにしたい。Kiro CLI（`kiro-cli`）は非対話実行（`kiro-cli chat --no-interactive`）を公式にサポートしており、標準入力でプロンプトを渡せる。ツールの承認も `--trust-tools` で細かく指定できるため、agy の `--dangerously-skip-permissions`（全許可）より狭い権限で実行できる。

別リポジトリへ分離する必要はない。agy 依存は `tools/backends/` と数か所の分岐に閉じており、設定ファイルの `backend` 値を増やす方式で足りる。

## 決定事項

1. `backend: "kiro"` を新設し、**agy と並存**させる。どちらを使うかは `routes` が指す profile で決める。routes の向き先を変えるだけで切り替えと切り戻しができる。
2. **自動 fallback は行わない**。agy の認証・クォータ障害時に kiro へ自動で切り替えない（ADR 0002・0004 の方針を踏襲）。切り替えは設定変更による人の判断とする。
3. 実装は `tools/backends/` に `kiro_client.py`（プロセス起動）と `kiro_runner.py`（コード編集）を追加する。`agy_client.py` / `agy_runner.py` の構造をそろえ、両者のコードは共有しない（YAGNI）。共通化は 2 つ目の実装が安定してから別作業で判断する。
4. 起動方式は次のとおりとする（詳細は SBOS-DD-005 §2.2・§4.2、SBOS-DD-004 §3.7）。

   | 項目 | 決定 |
   | :--- | :--- |
   | コマンド | `kiro-cli chat --v3 --no-interactive`。ハーネスは常に `--v3` を明示する（公式の推奨。既定値に依存しない） |
   | プロンプトの渡し方 | 位置引数ではなく**標準入力**で渡す。Windows のコマンドライン長制限と、プロセス一覧への内容露出を避ける |
   | テキスト応答器 | 空の一時ディレクトリを cwd とし、`--trust-tools=`（ツールを一切信頼しない）で起動する |
   | コード編集 | サテライトの作業ツリーを cwd とし、`--trust-tools` に編集用ツールだけを渡す。シェル実行は信頼しない |
   | `--trust-all-tools` | 使わない（最小権限） |
   | 認証 | Kiro CLI のログイン情報、または環境変数 `KIRO_API_KEY`。母艦は認証情報を読まず、記録しない |

5. 外部送信ポリシー（ADR 0004 の `agy_external_send`）は **kiro にも同じ設定を適用する**。許可リストと秘密ファイル拒否を別設定に分けない。認可関数 `authorize_agy_execution` を kiro の起動前にも呼ぶ。関数名の改名は後続作業とし、本 ADR では互換のため維持する。
6. エラー分類は、認証失効を `KIRO_AUTH`、クォータ・レート制限を `KIRO_QUOTA` として新設する。ポリシー拒否は共通の `AGY_POLICY_DENIED` を再利用する（保存済みの state・メトリクスとの互換のため名称を変えない）。夜間ワーカーの安全中断は 3 分類（`*_AUTH`・`*_QUOTA`・`AGY_POLICY_DENIED`）を合算して連続回数を数える。
7. 起動前に、実行ファイルを `SBOS_KIRO_EXECUTABLE`、`PATH` 上の `kiro-cli` の順で解決する。見つからなければ `KiroNotFoundError` とし、文字列 `kiro-cli` へのフォールバックはしない（agy と同じ方針）。
8. JEV（Ollama への直接接続）は本 ADR の対象外であり、変更しない。

## 結果・影響

- agy が使えない日でも、profile を切り替えるだけで夜間ワーカーを動かせる。
- kiro 経路の権限は agy より狭い。ただし `fs_write` を信頼すると、V3 ではファイル削除ツールも同じ権限に含まれる（公式仕様）。作業ツリーの保護は引き続き `edit_guard` が担う。
- Kiro CLI はグローバル steering（`~/.kiro/steering/`）と、サテライト内の `.kiro/` を読み込む。この内容が応答形式（特に JSON 出力）に影響する可能性がある。専用 agent（`--agent`）で影響を切り離せるかは、実機確認の項目とする。
- Kiro CLI が作業ツリーに作る成果物（`.kiro/` 配下など）が確認できた場合は、`GENERATED_ARTIFACT_GITIGNORE_ENTRIES` と `edit_guard` の保護対象に追加する。
- 設定変更は `lru_cache` のため、新しい Python プロセスで反映する。

## 未確認事項（実装前の実機確認）

公式ドキュメント（2026-12-07 取得）と `kiro-cli chat --help`（検証環境のバージョン 3.4.0）の範囲で設計した。次の点は実機で確認してから実装に入る。

| 確認項目 | 確認方法 | 結果によって変わる設計 |
| :--- | :--- | :--- |
| 標準入力のみでプロンプトを渡せるか（位置引数なし） | fake ではなく実 `kiro-cli` に短い質問を渡す | 渡せない場合は位置引数へ変更し、長いプロンプトの扱いを再設計する |
| `--trust-tools=`（空）で応答のみが得られ、ツール呼び出しが拒否されるか | 空の一時ディレクトリで実行 | 失敗する場合は `--trust-tools` に読み取り系の最小集合を指定する |
| `fs_read,fs_write` の指定が 3.4.0 で有効か | 一時リポジトリで 1 ファイル編集 | 無効な場合は V3 のツール ID を指定する |
| 標準出力に ANSI やツールカードが混ざるか | 出力のバイト列を確認 | 混ざる場合は `--output-format stream-json` の最終メッセージ抽出に切り替える |
| グローバル steering が JSON 応答を乱すか | `expect_json` の応答を 5 回試す | 乱れる場合は専用 agent を作り `profile.agent` で指定する |
| 作業ツリーに作られる成果物 | 実行前後の `git status` を比較 | 成果物があれば保護対象と `.gitignore` 管理対象へ追加する |
| 認証失効・クォータ超過時の終了コードと標準エラーの文言 | 無効な API キーで実行 | 判定キーワードの表を実測値で確定する |
| 未信頼ワークスペースで確認プロンプトが出て停止しないか | サテライトで非対話実行 | 停止する場合は `--trust-workspace` の採用を検討する |

## 代替案

| 案 | 内容 | 採用しない理由 |
| :--- | :--- | :--- |
| agy を kiro に置き換える | `agy_*` を廃止して `kiro_*` に一本化 | agy が使える環境で戻せなくなる。ADR 0001 の切り戻し容易性を損なう |
| 別リポジトリに分離する | kiro 版の母艦を別に持つ | LangGraph・ガード・スキーマを二重管理することになる |
| `agy_client` に kiro 分岐を入れる | 既存ファイルに条件分岐を追加 | 例外名・環境変数名が agy 固定で、責務が混ざる |
| 自動 fallback（agy 障害時に kiro） | 障害検知で自動切替 | 外部送信先が実行時に変わり、ADR 0004 の認可と矛盾する |
