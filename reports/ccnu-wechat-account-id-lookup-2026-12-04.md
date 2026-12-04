# CCNU 公众号原始 ID 清单（2026-12-04）

- 清单账号：58 个（用户最终清单，含 3 个带 ✅）
- 已取得原始 ID：55 个
- 未取得：3 个
- 取得方式：数据库既有核验 4 个；复用已保存 DataX search 结果 20 个；API 精确匹配 31 个。
- 查询专用实际计费：**$0.64**（32 次成功响应，$0.02/次；transport_error 无响应未计费）。
- 调用纪律：每个账号每次只发 1 次 search，不翻页；只接受 `item.name` 与账号名完全相等且唯一的 item。
- 幂等键保留在 `wx_dx_calls`；补跑复用原 key，首次已结算则不会重复收费。

## 已取得

| 账号 | 原始 ID | 来源 |
|---|---|---|
| 华中师范大学 | `gh_cb514a0f955c` | verified |
| 华中师范大学研究生院 | `gh_e1ed601808a1` | verified_saved_search |
| 华中师范大学计算机学院 | `gh_3f257a5c306f` | verified_api_search |
| 平安华大 | `gh_80d568bb1321` | verified |
| 华中师范大学本科生院 | `gh_c0d885f89720` | verified_saved_search |
| 华中师范大学学生会 | `gh_e424171c119d` | verified_api_search |
| 华大就业汇 | `gh_ae44fa0ad7bd` | verified_saved_search |
| 华中师范大学图书馆 | `gh_620be2f934cc` | verified_api_search |
| 华中师范大学信息管理学院 | `gh_58ed387d2544` | verified_api_search |
| 华中师范大学人工智能教育学部 | `gh_000f9ba44930` | verified_api_search |
| 华中师范大学新闻传播学院 | `gh_ac7ec6987e01` | verified_api_search |
| 华中师大大学生体育健康教育中心 | `gh_ce0e670c99f5` | verified |
| 华大青年 | `gh_55567d7e6047` | verified_api_search |
| 华大桂声 | `gh_97e23119e773` | verified_api_search |
| 华大发布 | `gh_cebf6c0b0d63` | verified_api_search |
| 华中师范大学心理中心 | `gh_7274e3e099cb` | verified_api_search |
| 华中师范大学文学院 | `gh_41c33f8c03d7` | verified_api_search |
| 华中师大体育学院 | `gh_f8dff1e1a878` | verified_saved_search |
| 华师之声VOC | `gh_9db88b8aecff` | verified_api_search |
| 华中师范大学资助中心 | `gh_12b362490f94` | verified_api_search |
| 华中师范大学博物馆 | `gh_970a869c3652` | verified_api_search |
| 华大研究生 | `gh_4850d7ce7b0f` | verified_api_search |
| 华中师范大学公共管理学院 | `gh_7548db769d24` | verified_saved_search |
| 华中师范大学研究生会 | `gh_c82e38c6f0b0` | verified_api_search |
| 华中师范大学沃隆港联合学院 | `gh_265de77a7870` | verified_api_search |
| 华中师范大学MBA | `gh_07a1767f3bbc` | verified_api_search |
| 华中师范大学家庭教育研究中心 | `gh_6d613276a938` | verified_saved_search |
| 华中师大心理学院 | `gh_cd671fa74301` | verified_api_search |
| 华中师范大学学报人文社会科学版 | `gh_5dcaa5db7ce3` | verified_saved_search |
| 当代师范生 | `gh_0bc1392d3a08` | verified_api_search |
| 华大美美与共 | `gh_e1edf63ba0c7` | verified_api_search |
| 华中师范大学生物博物馆 | `gh_ab1d328c67a7` | verified_api_search |
| 华中师范大学前沿交叉研究院 | `gh_a84f660466c1` | verified_api_search |
| 华大数统 | `gh_937b1c9514b6` | verified_saved_search |
| 华中师范大学国际部暨港澳台办 | `gh_73e4c6b54e81` | verified_api_search |
| 华大生科院 | `gh_dc31bb7ffb61` | verified_api_search |
| 素质课程中心 | `gh_bd6908586692` | verified_api_search |
| 华大先锋 | `gh_e09dfbff98e9` | verified_api_search |
| 视频课程与教师发展 | `gh_0d885ad50c88` | verified_api_search |
| 廉洁华大 | `gh_6972a94d4dfb` | verified_api_search |
| 华中师范大学音乐学院 | `gh_8b1a1fe37195` | verified_saved_search |
| 华中师范大学美术学院 | `gh_e1d7ef140e04` | verified_saved_search |
| 华中师范大学马克思主义学院 | `gh_c74845653c2f` | verified_api_search |
| 华中师范大学化学学院 | `gh_71b1e4c9a110` | verified_saved_search |
| 华中师范大学社会学院 | `gh_607548e7e2b4` | verified_saved_search |
| 华中师范大学政治与国际关系学院 | `gh_bad5c0bca296` | verified_saved_search |
| 华中师大法学院 | `gh_357cb44fbbaf` | verified_saved_search |
| 爱在华师CCNU | `gh_6e3a47dca96e` | verified_saved_search |
| 华中师范大学本科招生办 | `gh_6ef275f35efd` | verified |
| 华中师范大学历史文化学院 | `gh_b5831e10d26e` | verified_saved_search |
| 华中师范大学档案馆校史馆 | `gh_8e0dd6521ab7` | verified_saved_search |
| 华中师范大学外国语学院 | `gh_20f31a6a44b6` | verified_saved_search |
| 华中师范大学中国农村研究院 | `gh_83be6475f2ce` | verified_saved_search |
| CCNU政研学子 | `gh_5b52fb661b87` | verified_saved_search |
| 华中师范大学工会 | `gh_a1567270f32f` | verified_api_search |

## 未取得

| 账号 | 结果 |
|---|---|
| 华中师范大学幼儿园 | unknown |
| 华中师范大学政治学部 | unknown |
| 绿色农药全国重点实验室 武汉 | unknown |
