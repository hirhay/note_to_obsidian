# note_to_obsidian

note.com のクリエイターページから記事を取得し、Obsidian Vault に Markdown（YAMLフロントマター付き）として保存するスクリプトです。画像や添付をローカルに保存し、本文中の参照も相対パスに書き換えます。インクリメンタル同期のための `state.json` を出力します。

## 特徴

- RSS が見つかれば RSS からURL収集
- さらに公式API（`/api/v2/creators/<user>/contents?kind=note&page=n`）から全件ページング取得（優先）
- HTMLの一覧ページもフォールバックとしてクロール
- 本文HTMLから主要要素を抽出し、前処理→Markdown化→後処理
- 画像/添付（PDF等）を `_assets/<note_id>/` に保存し、本文の参照を書き換え
- YouTube 埋め込みへの対応（例: `![](https://www.youtube.com/watch?v=...)` に変換）
- 埋め込み（iframe等）でURLを失わないようフォールバック（裸URL化）
- `state.json` に取得メタ・ハッシュを保持し、更新検知して再取得

## インストール

Python 3.12+ を想定しています。

```
pip install -r requirements.txt
```

（開発時チェック用に Ruff を使う場合は `pip install ruff` を追加してください）

## 使い方（例）

```
python note_to_obsidian.py \
  --user note_ID \
  --vault "/path/to/ObsidianVault" \
  --category-dir "NotesFromNote" \
  --interval 0.7
```

主なオプション:

- `--user`: note のユーザーID（`@` なし）
- `--vault`: 出力先の Obsidian Vault のルート
- `--category-dir`: Vault 内の保存先フォルダ名（既定: `NotesFromNote`）
- `--interval`: リクエスト間隔秒（既定: 0.7）
- `--max-pages`: API/一覧のページング上限（0 は無制限、既定: 20）
- `--limit`: 取得記事数の上限（0 は制限なし）
- `--state-dir`: `state.json` を保存する Vault 直下の相対ディレクトリ（既定: `.note_sync`）
- `--force`: 既存記事も再取得して上書き
- `--debug`: 収集件数やURLの内訳を表示（RSS/API/一覧ごとの件数を表示）
- `--max-pages`: API/一覧のページング上限（0 は無制限、既定: 20）
- `--config`: 不要行・末尾除去の外部ルール（YAML/TOML）。存在しなければ既定ルールを使用（既定パス: `local_rules.yaml`）

ヒント:

- 初回実行時は `--force` の指定を推奨（既存の state とハッシュ不整合がある場合に確実に再取得できます）。
- 古い記事まで全件取りたい場合は `--max-pages 0`（無制限）を推奨。
- 進捗や収集内訳を見たい場合は `--debug` を付けてください。

## 出力例

```
<VAULT>/
  NotesFromNote/
    _assets/
      <note_id>/
        img_001.jpg
        file_001.pdf
    2025/
      2025-09-01_タイトル短縮.md
  .note_sync/
    state.json
```

## プラグイン前提での埋め込みについて

- YouTube は `![](https://www.youtube.com/watch?v=VIDEO_ID)` の形式で出力します。Obsidian 環境やプラグインによっては、この形式でプレビュー表示されます。
- その他の iframe は裸URLの単独行になるよう調整しています。Rich Links / oEmbed 等の埋め込み系プラグインで検出されることがあります。
- うまく埋め込まれない場合は、プラグインの設定（自動レンダリング / 埋め込み許可）や、プレーンな単独行URLであることをご確認ください。
- Obsidian上でYoutubeの埋込動画が表示されないケースがあります。Markdown中には書かれていて、行頭で改行すると表示されます。

## 既知の制限

- note 側のDOM構造や仕様変更により、抽出ロジックが影響を受ける場合があります。
- JavaScript 実行後に挿入される埋め込み（Lazy Load 等）は、初期HTMLに実体が無いことがあります。
  - オンライン取得時はスクリプト側でフォールバック処理を行いますが、ローカル保存HTMLからの変換では情報が欠落している可能性があります。
  - 必要であれば SingleFile 等の拡張機能で「JS 適用後の DOM」を保存してから変換してください。

## ライセンス

このリポジトリにはサードパーティ依存が含まれます。各ライブラリのライセンスに従います。

## 外部ルールファイル（不要行・末尾除去）

`--config` で指定した YAML/TOML の内容で、不要行の除去や末尾フッターの削除ルールを上書きできます。デフォルトは `local_rules.yaml` ですが、存在しない場合は同梱の `local_rules.example.yaml` を読み込みます（個人設定をそのまま書く場合は `local_rules.yaml` を作成してください）。`local_rules.yaml` は個人設定のため `.gitignore` 済みです。

YAML の例:

```
banned_tail:
  - ダウンロード
  - copy
banned_tail_regex:
  - "^\s*</[^>]+>\s*$"
  - "/rss>$"
remove_lines_contains:
  - "Powered by RSS"
```

動的ルール:
- 著者名（記事から抽出）とユーザーID（`--user`）の両方を含む行は自動で除去されます（プロフィール署名などを想定）。
