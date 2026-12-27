# ADR 0005: Kiro CLI バックエンドを agy と並存させて追加する

- **日付**: 2026年12月
- **ステータス**: Accepted（実装済み。routes は agy のまま。kiro への切り替えは設定変更による人の判断）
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
   | コマンド | `kiro-cli chat --v3 --no-interactive --agent <専用agent> --trust-tools=...`。ハーネスは常に `--v3` を明示する（公式の推奨。既定値に依存しない） |
   | プロンプトの渡し方 | 位置引数ではなく**標準入力**で渡す。Windows のコマンドライン長制限と、プロセス一覧への内容露出を避ける |
   | 権限の制限 | **専用 agent で行う**。`--trust-tools` は「確認なしで実行する範囲」を指定するだけで、ユーザーのグローバル `permissions.yaml` が許可済みのツール（`shell`・`fs_write` など）を拒否できない（実機確認済み）。agent の `tools` で見えるツールを絞り、`permissions` の `deny` を重ねる |
   | テキスト応答器 | agent `sbos-text`（`tools: []`、`capability: all` を deny）。空の一時ディレクトリを cwd とする。`--trust-tools=` も併用する |
   | コード編集 | agent `sbos-edit`（`tools: ["read", "write"]`、`shell`・`web_fetch`・`web_search`・`subagent` を deny）。サテライトの作業ツリーを cwd とし、`--trust-tools=fs_read,fs_write` を併用する |
   | agent 定義の配置 | `--agent` は名前解決のみでパス指定できない。起動前に cwd の `.kiro/agents/` へ定義を生成し、終了後（失敗・タイムアウト時を含む）に自分が作ったファイルとディレクトリだけ削除する。同名ファイルが既にあれば上書きせず中止する。agent が見つからなければ kiro-cli は非0で終了するため、制限なしでは動かない |
   | `--trust-all-tools` | 使わない（最小権限） |
   | モデル | `profile.model` を `--model` に渡す。`models.yaml` の `kiro_default` は `claude-haiku-5.5`（0.06x credits、最安）。`kiro-default` または空を指定すると `--model` を渡さず、kiro-cli の既定モデル（auto）を使う。モデルIDは英数字始まりの `[A-Za-z0-9._-]` のみ許可し、オプション注入を防ぐ。存在しないIDは kiro-cli が非0で終了するため、別モデルへ黙って切り替わらない |
   | 認証 | Kiro CLI のログイン情報、または環境変数 `KIRO_API_KEY`。母艦は認証情報を読まず、記録しない |

5. 外部送信ポリシー（ADR 0004 の `agy_external_send`）は **kiro にも同じ設定を適用する**。許可リストと秘密ファイル拒否を別設定に分けない。認可関数 `authorize_agy_execution` を kiro の起動前にも呼ぶ。関数名の改名は後続作業とし、本 ADR では互換のため維持する。
6. エラー分類は、認証失効を `KIRO_AUTH`、クォータ・レート制限を `KIRO_QUOTA` として新設する。ポリシー拒否は共通の `AGY_POLICY_DENIED` を再利用する（保存済みの state・メトリクスとの互換のため名称を変えない）。夜間ワーカーの安全中断は 3 分類（`*_AUTH`・`*_QUOTA`・`AGY_POLICY_DENIED`）を合算して連続回数を数える。
7. 起動前に、実行ファイルを `SBOS_KIRO_EXECUTABLE`、`PATH` 上の `kiro-cli` の順で解決する。見つからなければ `KiroNotFoundError` とし、文字列 `kiro-cli` へのフォールバックはしない（agy と同じ方針）。
8. JEV（Ollama への直接接続）は本 ADR の対象外であり、変更しない。

## 結果・影響

- agy が使えない日でも、profile を切り替えるだけで夜間ワーカーを動かせる。
- kiro 経路の権限は agy より狭い。ただし `fs_write` を信頼すると、V3 ではファイル削除ツールも同じ権限に含まれる（公式仕様）。作業ツリーの保護は引き続き `edit_guard` が担う。
- Kiro CLI はグローバル steering（`~/.kiro/steering/`）と、サテライト内の `.kiro/` を読み込む。実機で JSON 応答を 3 回試し、いずれも解析できた。乱れた場合は steering の影響を再検討する。
- 実機確認では、kiro-cli 実行後の作業ツリーに成果物は残らなかった（agent 定義は終了時に削除）。そのため `edit_guard` の保護対象と `GENERATED_ARTIFACT_GITIGNORE_ENTRIES` への追加は行っていない。成果物が確認された場合に追加する。
- 設定変更は `lru_cache` のため、新しい Python プロセスで反映する。

## 実機確認の結果

公式ドキュメント（2026-12-07 取得）、検証環境の kiro-cli 3.8.2 で確認した。実機テストは `tests/test_kiro_live_integration.py`（`integration` マーカー、`uv run pytest -m integration tests/test_kiro_live_integration.py`）で再実行できる。

| 確認項目 | 結果 | 反映 |
| :--- | :--- | :--- |
| 標準入力のみでプロンプトを渡せるか | 渡せる | 決定どおり |
| 標準出力に ANSI やツールカードが混ざるか | 混ざらない（sandbox の通知は標準エラーに出る） | `--output-format` 切替は不要 |
| `--trust-tools=`（空）でツールが拒否されるか | **拒否されない**。グローバル `permissions.yaml` が許可済みのため、`fs_write` と `shell` が実行された | 専用 agent で制限する方式に変更 |
| `fs_read,fs_write` の指定でシェルが拒否されるか | **拒否されない**（同上） | 同上 |
| 専用 agent でツールが拒否されるか | 拒否される。`sbos-text` はファイル作成もシェルも不可、`sbos-edit` は編集のみ可（統合テストで確認） | 本 ADR の決定に反映 |
| `--agent` にパスを渡せるか | 渡せない（名前解決のみ。not found で終了コード 4） | cwd に一時生成する方式 |
| グローバル steering が JSON 応答を乱すか | 3 回とも解析できた | 専用 agent の `prompt` は最小のまま |
| 作業ツリーに作られる成果物 | なし（実行後の `git status` は編集したファイルのみ） | 保護対象の追加なし |
| 認証失効・クォータ超過時の終了コードと文言 | **未確認**。無効な `KIRO_API_KEY` はログイン済みセッションがあるため無視された | 判定キーワードは暫定値（`classify_kiro_exit`） |
| 未信頼ワークスペースで確認プロンプトが出て停止しないか | **未確認**。検証した一時ディレクトリでは停止しなかった。ただし信頼済みかは未確認 | 停止する環境では `--trust-workspace` を検討 |

## 代替案

| 案 | 内容 | 採用しない理由 |
| :--- | :--- | :--- |
| agy を kiro に置き換える | `agy_*` を廃止して `kiro_*` に一本化 | agy が使える環境で戻せなくなる。ADR 0001 の切り戻し容易性を損なう |
| 別リポジトリに分離する | kiro 版の母艦を別に持つ | LangGraph・ガード・スキーマを二重管理することになる |
| `agy_client` に kiro 分岐を入れる | 既存ファイルに条件分岐を追加 | 例外名・環境変数名が agy 固定で、責務が混ざる |
| 自動 fallback（agy 障害時に kiro） | 障害検知で自動切替 | 外部送信先が実行時に変わり、ADR 0004 の認可と矛盾する |
