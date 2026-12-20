# 同进程双窗的焦点与授权 · 分次记录

2026-12-19 共 12 个独立夹具实例。批次与分母见[实验说明](../windows-probe.md)，时间均取 UTC。

焦点列记录三次采样中第二窗有焦点、文本未变、目标窗激活次数为零同时成立的次数。应用列表示清单是否另列 PID。两窗列表示是否授权了两个 HWND。

| 实例 | 时间 | 应用 | 两窗 | 焦点 | 目标计数 | 第二窗读树 |
|---|---|---|---|---|---:|---|
| oneX1 | 15:16:59 | 否 | 否 | 3/3 | 1 | 报错 |
| plusX1 | 15:17:02 | 是 | 否 | 3/3 | 1 | 报错 |
| plusX2 | 15:17:06 | 是 | 否 | 3/3 | 1 | 报错 |
| oneX2 | 15:17:10 | 否 | 否 | 3/3 | 1 | 报错 |
| oneX3 | 15:17:13 | 否 | 否 | 3/3 | 1 | 报错 |
| plusX3 | 15:17:17 | 是 | 否 | 3/3 | 1 | 报错 |
| plusY1 | 15:17:34 | 是 | 否 | 3/3 | 1 | 超出清单 |
| twoY1 | 15:17:38 | 是 | 是 | 3/3 | 1 | 成功 |
| twoY2 | 15:17:42 | 是 | 是 | 3/3 | 1 | 成功 |
| plusY2 | 15:17:46 | 是 | 否 | 3/3 | 1 | 超出清单 |
| plusY3 | 15:17:49 | 是 | 否 | 3/3 | 1 | 超出清单 |
| twoY3 | 15:17:53 | 是 | 是 | 3/3 | 1 | 成功 |

## 可复核数据

下方 JSON 的 SHA-256 为 `4f83b2c405674aa6739a8bcddd73ba7b184d7a152817d05ba45c33110ba77f09`。取代码块内 UTF-8 正文，换行统一为 LF，包含末尾一个换行。每个样本最后一列为临时来源记录的 SHA-256。

<details>
<summary>展开脱敏数据、字段顺序和脚本摘要</summary>

```json
{
  "date": "2026-12-19",
  "environment": "same as windows-probe.json",
  "probe_sha256": {
    "focus3.py": "2b7ed07b237aaee5a689f364bb130ce36cc0cb5ebd553fd0dd778b9f57232035",
    "focus4.py": "ea1fd62c08821259b912e7900b761dc84c245ad01815151a86349369cecb0e4c"
  },
  "columns": [
    "case",
    "probe",
    "utc",
    "application_pid_in_manifest",
    "second_window_in_manifest",
    "input_effect",
    "click_effect",
    "focus_samples",
    "secondary_error",
    "outside_manifest_message",
    "other_observed",
    "form_final",
    "images",
    "record_sha256"
  ],
  "trials": [
    ["oneX1",3,"2026-12-19T15:16:59+00:00",false,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,null,false,"1|initial春天 AF 206",0,"dda253af114d5b1cb0416715f990ddb2f98e822e9798cc1f80baf8914d9ebb6d"],
    ["plusX1",3,"2026-12-19T15:17:02+00:00",true,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,null,false,"1|initial春天 AF 206",0,"e5e412604d21367181494778aedb29f030f4c5b4807ccb53ec136f0142bd392a"],
    ["plusX2",3,"2026-12-19T15:17:06+00:00",true,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,null,false,"1|initial春天 AF 206",0,"42dd5ecb56c6791b9adf8289b6fcb750c3fb1fd4291d11c3091f21afe230ac17"],
    ["oneX2",3,"2026-12-19T15:17:10+00:00",false,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,null,false,"1|initial春天 AF 206",0,"ea3fff24c875794d866d958fec28f21cb8a8fd39b9839c4efcc8e51df82a4c69"],
    ["oneX3",3,"2026-12-19T15:17:13+00:00",false,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,null,false,"1|initial春天 AF 206",0,"d8ec307dbcb16139eb11123dbe01efadee60ea9d4625fe588862102de13e08a2"],
    ["plusX3",3,"2026-12-19T15:17:17+00:00",true,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,null,false,"1|initial春天 AF 206",0,"91ba50fbc2b0e7c07c46609c7f541ba190eabccaf7708e029d5e471e52cca271"],
    ["plusY1",4,"2026-12-19T15:17:34+00:00",true,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,true,false,"1|initial春天 AF 206",0,"3e7072fb0a59572dccff55dd54321515ff0af61ad40deed6c50905714da3ace2"],
    ["twoY1",4,"2026-12-19T15:17:38+00:00",true,true,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],false,null,true,"1|initial春天 AF 206",0,"746411a2d8d325e1de51b6e31ce1a04a63e72beeab2f4f75f510883219ad9769"],
    ["twoY2",4,"2026-12-19T15:17:42+00:00",true,true,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],false,null,true,"1|initial春天 AF 206",0,"4718eb5958e804c37d0b6164f1f5d9502c1d08d4403c96171767a93f65d5c551"],
    ["plusY2",4,"2026-12-19T15:17:46+00:00",true,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,true,false,"1|initial春天 AF 206",0,"826156fe318ff143ee391c0a9011c5a125d403eb5c5fb2b5a6cc4c632061e23d"],
    ["plusY3",4,"2026-12-19T15:17:49+00:00",true,false,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],true,true,false,"1|initial春天 AF 206",0,"acb4c9427a4c34227be8075b33f38a3376f241ec906b8a837a707b5e23578404"],
    ["twoY3",4,"2026-12-19T15:17:53+00:00",true,true,"unverifiable","unverifiable",["True|unchanged|0","True|unchanged|0","True|unchanged|0"],false,null,true,"1|initial春天 AF 206",0,"cb1092fbdd2f1129376e2133a3d16186e3d3ec902a444cdcf42efebffdcfe92b"]
  ]
}
```

</details>
