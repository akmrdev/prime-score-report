# TSE Prime Stock Score Report (Ver.2)

東証プライム銘柄を対象に、複数指標スコアリング（-1〜+1）で底値圏候補を抽出し、
GitHub PagesでHTMLレポートを自動公開するシステムです。

## 対象条件

- 東証プライム市場・国内株式
- 株価 1,000円以上4,500円未満
- 時価総額 1,000億円以上
- 20日平均売買代金 1億円以上

## スコア条件（Ver.2）

必須ゲート：

- 252日下落率 -15％以下 かつ 業種中央値より5ポイント以上深い下落
- ATR比（ATR5/ATR20）0.9以下 かつ 直近5日で安値更新なし

最終スコアは各指標を -1〜+1 に正規化し加重平均したうえで、
業種中央値との差の半分を差し引いて業種中立化します。

- 下落位置（業種相対） 0.20
- 値幅縮小 0.15
- 反転拡大 0.20
- TOPIX相対力 0.05
- 出来高フロー 0.15
- 信用残分解（制度信用のみ） 0.15
- 移動平均乖離（ATR正規化） 0.10

購入候補は、ゲート通過・反転拡大スコアがプラス・調整後スコア0.40以上の銘柄です。

## 自動実行

GitHub Actions（`.github/workflows/daily-report.yml`）が平日16:30（JST）に実行され、
`data/scores_latest.csv`、`data/snapshots/YYYY-MM-DD.csv`、`docs/index.html` を更新してコミットします。

GitHub Pages の公開元は `main` ブランチの `/docs` です。

## ローカル実行

```bash
pip install -r requirements.txt
python src/score_v2.py          # 全銘柄
python src/score_v2.py --limit 30   # 動作確認用に先頭30銘柄のみ
```

## データソースと注意点

現行プロトタイプは、JPX上場銘柄一覧、Yahoo Finance chart API、および
JPX公表値に基づく信用残高・時価総額JSONを使用します。
自動取得が失敗する場合は `data/errors_latest.csv` に記録されます。

本番運用では、データ利用条件を確認のうえ、必要に応じてJ-Quants APIなど公式データソースへの移行を検討してください。
スコアは銘柄選定の補助情報であり、売買を推奨するものではありません。
