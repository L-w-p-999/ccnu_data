# 平安华大单篇后处理状态（2026-12-03）

已从已采集的真实pilot.sqlite3执行既有发布流水线（显式部分试验范围）。不重新抓取，不调用DataX，不更改正式全校LATEST。

- 原文《防患于未“燃”，平安伴校园》，WX-160f0bae0b41d617，原始解析1043字符。
- Snapshot完成：1篇。
- Quality完成：1篇保留-可直接用，0篇丢弃。
- M1完成：正文清洗后979字符，1篇统一文档、3个切块，分池news_archive；微信来源与未完成采集缺口保留。
- M2真实模型未运行：待推理1篇、缓存0，缺少DASHSCOPE_API_KEY；DataX密钥不能替代。
- 03_m1/documents.jsonl.gz为M1中间产物，不能当作完成语义加工的05_delivery正式交付。
- M3未运行，无最终LATEST，不能宣称完整目标完成。图片未抓取，content_status仍partial。

可续跑命令（本地.env配置模型密钥后）：

```sh
python3.14 tools/ccnu_wechat_datax.py publish --config data/ccnu_wechat_datax/single-account-test/config.json --allow-partial-publish --resume-release data/ccnu_wechat_datax/single-account-test/releases/pingan-single-processing-20261203
```

运行日志：data/ccnu_wechat_datax/single-account-test/process-single-20261203.log
阶段证据：releases/pingan-single-processing-20261203/pipeline_state.json

此命令仅为现有一篇样本做部分试验交付，不能把115条URL或该账号全量采集标为完成。

## 模型处理完成与复核

用户提供的模型密钥已保存到本地忽略的.env，权限0600，未写入跟踪配置。联网恢复后只使用既定qwen-flash成功推理1篇，模型调用约2.136秒，生成183个输出token；没有使用OCR或其他模型。先前沙箱网络失败的尝试未产生模型加工结果。

M2导出1篇文档、3个切块、4个主题标签，摘要来源llm:qwen-flash；M3校验通过，模型覆盖率100%，8份校验文件通过，无错误或警告。试验LATEST已更新，正式全校LATEST未修改。后续用户再次要求处理时仅离线复核并复用成功结果，未重复调用模型。

最终文件：data/ccnu_wechat_datax/single-account-test/releases/pingan-single-processing-20261203/05_delivery/documents.jsonl.gz

这是单篇部分采集试验结果；图片未采集，content_status保留partial，其余账号URL仍未完成。不代表公众号全量目标完成。金额无法由当前token统计直接准确换算，以百炼账单为准。
