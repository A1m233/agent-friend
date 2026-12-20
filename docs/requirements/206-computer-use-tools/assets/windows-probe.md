# 单窗回执和旧引用 · 分次记录

2026-12-19 共 29 个独立夹具实例。批次与分母见[实验说明](../windows-probe.md)，时间均取 UTC。

“再读”指两次点击之间调用驱动读树。版本指重试时是否附带旧版本。间隔从第一次点击返回开始计时。短横线表示不适用或该版未采集。

| 实例 | 时间 | 再读 | 版本 | 间隔 ms | 旧引用再次点击 | 最终计数 |
|---|---|---|---|---:|---|---:|
| repeat1 | 15:10:20 | — | — | — | — | 1 |
| repeat2 | 15:10:23 | — | — | — | — | 1 |
| repeat3 | 15:10:26 | — | — | — | — | 1 |
| deny | 15:10:28 | — | — | — | — | 0 |
| stale | 15:10:32 | 是 | 是 | — | error | 1 |
| oldCheck1 | 15:10:46 | 是 | 是 | — | stale_revision | 1 |
| oldControl1 | 15:10:50 | 是 | 否 | — | stale_element_token | 1 |
| oldControl2 | 15:10:53 | 是 | 否 | — | stale_element_token | 1 |
| oldCheck2 | 15:10:57 | 是 | 是 | — | stale_revision | 1 |
| oldCheck3 | 15:11:00 | 是 | 是 | — | stale_revision | 1 |
| oldControl3 | 15:11:04 | 是 | 否 | — | stale_element_token | 1 |
| oldCheck1NoRead | 15:11:25 | 否 | 是 | — | unverifiable | 2 |
| oldControl1NoRead | 15:11:29 | 否 | 否 | — | unverifiable | 2 |
| oldControl2NoRead | 15:11:32 | 否 | 否 | — | unverifiable | 2 |
| oldCheck2NoRead | 15:11:36 | 否 | 是 | — | unverifiable | 2 |
| oldCheck3NoRead | 15:11:39 | 否 | 是 | — | unverifiable | 2 |
| oldControl3NoRead | 15:11:42 | 否 | 否 | — | unverifiable | 2 |
| oldCheckARead | 15:14:03 | 是 | 是 | 1500 | stale_revision | 1 |
| oldControlANoRead | 15:14:07 | 否 | 否 | 1500 | unverifiable | 2 |
| oldCheckANoRead | 15:14:12 | 否 | 是 | 1500 | unverifiable | 2 |
| oldControlARead | 15:14:16 | 是 | 否 | 1500 | stale_element_token | 1 |
| oldControlBRead | 15:14:21 | 是 | 否 | 1501 | stale_element_token | 1 |
| oldCheckBNoRead | 15:14:26 | 否 | 是 | 1500 | unverifiable | 2 |
| oldControlBNoRead | 15:14:31 | 否 | 否 | 1500 | unverifiable | 2 |
| oldCheckBRead | 15:14:36 | 是 | 是 | 1500 | stale_revision | 1 |
| oldCheckCNoRead | 15:14:41 | 否 | 是 | 1501 | unverifiable | 2 |
| oldCheckCRead | 15:14:46 | 是 | 是 | 1500 | stale_revision | 1 |
| oldControlCRead | 15:14:51 | 是 | 否 | 1500 | stale_element_token | 1 |
| oldControlCNoRead | 15:14:55 | 否 | 否 | 1501 | unverifiable | 2 |

## 可复核数据

下方 JSON 的 SHA-256 为 `47e820009cacfedc503599b0a40335035e12fc33cc3c1aabfefc761b148dddd3`。取代码块内 UTF-8 正文，换行统一为 LF，包含末尾一个换行。每个样本最后一列为临时来源记录的 SHA-256。

<details>
<summary>展开脱敏数据、字段顺序和脚本摘要</summary>

```json
{
  "date": "2026-12-19",
  "host": "Windows 10.0.26300.0 x64",
  "runtime": "Python 3.13.13 / Windows PowerShell 5.1 / WinForms",
  "driver": "cua-driver-rs-v0.77.1",
  "revision": "d1e7dc7e4111cf2eaab6a021a9e7ea72574e6558",
  "zip_sha256": "4c2aeeac1e755e955a9f361be066b3c731438ab617344736199e7e8bb6961f7b",
  "exe_sha256": "87f39b2c08dae07ef3e4a228666942a90e96d7cb63ca5e884d4a1d1fece4aee8",
  "probe_sha256": {
    "probe.py": "566fee5f3e3cbbfcf6b7123a8fa4beb8a3ddcc117649e43a5591374822732a51",
    "live.py": "d42b53d685d66c3999e42d4e2be2568cb32c2dcd0571b65568b7ba2f67d9bc1e",
    "trial2.py": "01062d394ee1e68ebfe684c10149328f712a47f8166ba56e17a353de570fcce1",
    "trial3.py": "1647615e7598aa146299c75ed9460df7a27271cdcf6ef56e3b8d094ec7d4def9",
    "trial4.py": "983d294323af57a4519d6a566edc4b89b23345e92e974909e3eab3f0cbdc99c4",
    "trial5.py": "4156a2cc6bccef7df6b3a1eba4d2dcf4ff6b3d084bf47802298b48e6eeba7fa5"
  },
  "discovery": [
    {
      "entry": "normal",
      "standard": {
        "protocol": "2025-06-18",
        "tools": 4,
        "bytes": 7515,
        "instructions_bytes": 159,
        "sha256": "e0a6724d9eed03c855eb1abe92bea5c0569b05051c39137e01c581eeeca23dd6"
      },
      "bounded": {
        "protocol": "2025-06-18",
        "tools": 4,
        "bytes": 7515,
        "instructions_bytes": 159,
        "sha256": "e0a6724d9eed03c855eb1abe92bea5c0569b05051c39137e01c581eeeca23dd6"
      }
    },
    {
      "entry": "live-pid",
      "standard": {
        "protocol": "2025-06-18",
        "tools": 1,
        "bytes": 5020,
        "instructions_bytes": 108,
        "sha256": "1a0102c135f88740b13d77dbb89064c9681ee97954527824d0231a9fd16baad8"
      },
      "bounded": {
        "protocol": "2025-06-18",
        "tools": 1,
        "bytes": 5020,
        "instructions_bytes": 108,
        "sha256": "1a0102c135f88740b13d77dbb89064c9681ee97954527824d0231a9fd16baad8"
      }
    },
    {
      "entry": "text",
      "standard": {
        "protocol": "2025-06-18",
        "tools": 63,
        "bytes": 159499,
        "instructions_bytes": 1534,
        "sha256": "1d84982b6323a920565a6c4ead0338c9a6d7af01c01362199dc9c4c5a1a75b8c"
      },
      "bounded": {
        "protocol": "2025-06-18",
        "tools": 63,
        "bytes": 159499,
        "instructions_bytes": 1534,
        "sha256": "1d84982b6323a920565a6c4ead0338c9a6d7af01c01362199dc9c4c5a1a75b8c"
      }
    },
    {
      "entry": "legacy",
      "standard": {
        "protocol": "2025-06-18",
        "tools": 63,
        "bytes": 159499,
        "instructions_bytes": 1534,
        "sha256": "1d84982b6323a920565a6c4ead0338c9a6d7af01c01362199dc9c4c5a1a75b8c"
      },
      "bounded": {
        "protocol": "2025-06-18",
        "tools": 63,
        "bytes": 159499,
        "instructions_bytes": 1534,
        "sha256": "1d84982b6323a920565a6c4ead0338c9a6d7af01c01362199dc9c4c5a1a75b8c"
      }
    }
  ],
  "trial_columns": [
    "case",
    "probe",
    "utc",
    "reread",
    "revision_on_retry",
    "gap_ms",
    "type_effect_or_code",
    "click_effect_or_code",
    "repeat_effect_or_code",
    "form_before_retry",
    "form_final",
    "last_tree_label",
    "images",
    "record_sha256"
  ],
  "trials": [
    ["repeat1",2,"2026-12-19T15:10:20+00:00",null,null,null,"unverifiable","unverifiable",null,null,"1|initial春天 AF 206","Count 1",0,"1f7a35039b4ff012f549991ce63cd0dcac6b86ab67b243c642cf870635e9b9cc"],
    ["repeat2",2,"2026-12-19T15:10:23+00:00",null,null,null,"unverifiable","unverifiable",null,null,"1|initial春天 AF 206","Count 1",0,"c069f153855aeb1a07d318277c260843b43bc44d346f339c4f2146208ba62b31"],
    ["repeat3",2,"2026-12-19T15:10:26+00:00",null,null,null,"unverifiable","unverifiable",null,null,"1|initial春天 AF 206","Count 1",0,"09623ea8609444c49b57700c848a05fbf305352b60d056ae7c39bc3a2313d56c"],
    ["deny",2,"2026-12-19T15:10:28+00:00",null,null,null,"permission_denied","permission_denied",null,null,"0|initial","Count",0,"9cbf97cec934b46a8339414b3821688afd91842324cdb809ddfd8f77bf79236e"],
    ["stale",2,"2026-12-19T15:10:32+00:00",true,true,null,"unverifiable","unverifiable","error",null,"1|initial春天 AF 206","Count 1",0,"97e46a7c8ea8ed71cc1df18fefee1fdb80789a1b72634f2fd46b65743f1a3c70"],
    ["oldCheck1",3,"2026-12-19T15:10:46+00:00",true,true,null,"unverifiable","unverifiable","stale_revision",null,"1|initial春天 AF 206","Count 1",0,"52a5d15677ac9c263b890959d55f238ecbbfe63ae96863a88084319080f9eda1"],
    ["oldControl1",3,"2026-12-19T15:10:50+00:00",true,false,null,"unverifiable","unverifiable","stale_element_token",null,"1|initial春天 AF 206","Count 1",0,"9885981dc76287baf7624c3a05a5c329ef9d6c87608ab5bb6d4684fc3036e30b"],
    ["oldControl2",3,"2026-12-19T15:10:53+00:00",true,false,null,"unverifiable","unverifiable","stale_element_token",null,"1|initial春天 AF 206","Count 1",0,"c3da14cf8d2a8fbb910647d82f95e4c6cb875cb715f17990f673e17f69114180"],
    ["oldCheck2",3,"2026-12-19T15:10:57+00:00",true,true,null,"unverifiable","unverifiable","stale_revision",null,"1|initial春天 AF 206","Count 1",0,"a6768fe42381d3ea3a8b50a2d365e4c2727bf4f03238eb5ee468deb966406167"],
    ["oldCheck3",3,"2026-12-19T15:11:00+00:00",true,true,null,"unverifiable","unverifiable","stale_revision",null,"1|initial春天 AF 206","Count 1",0,"c72e3aa45b5bc0de7888e63821bf6b46aa87289a73df3a7118414c205f62e781"],
    ["oldControl3",3,"2026-12-19T15:11:04+00:00",true,false,null,"unverifiable","unverifiable","stale_element_token",null,"1|initial春天 AF 206","Count 1",0,"d3b78a5a5d02a92acc151e9652aab024d8f1fee611427635411984dbf2b21c3a"],
    ["oldCheck1NoRead",4,"2026-12-19T15:11:25+00:00",false,true,null,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"a8de2b70eb93e6112f956845e166d34787ae3d2a2a7cc292be24ab8643a94b86"],
    ["oldControl1NoRead",4,"2026-12-19T15:11:29+00:00",false,false,null,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"a59e9b25bfb317a3f8988f055c983e21199b7ebc86e3ce7b24693848a6e14c79"],
    ["oldControl2NoRead",4,"2026-12-19T15:11:32+00:00",false,false,null,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"e7b4fe6ed3ffef872b66409b3245b124b5b8144278073ec53474f3284874cb8e"],
    ["oldCheck2NoRead",4,"2026-12-19T15:11:36+00:00",false,true,null,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"eedc55afa0a7e13fc82d6b1f9cb63a7a8bb6c0aa8da6085ff7c1f1ee4fb3e692"],
    ["oldCheck3NoRead",4,"2026-12-19T15:11:39+00:00",false,true,null,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"beb9774b95e550136bc588efb7d257948a363ab3128b580e8302b5432726207c"],
    ["oldControl3NoRead",4,"2026-12-19T15:11:42+00:00",false,false,null,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"6998c66dbc385036cc3fcdca0f016767957c16908a235e0cbeb90ffa1e359117"],
    ["oldCheckARead",5,"2026-12-19T15:14:03+00:00",true,true,1500,"unverifiable","unverifiable","stale_revision","1|initial春天 AF 206","1|initial春天 AF 206","Count 1",0,"464c96e3d7d6582f7c78a36a193c85cb587918a68d7ef4810f87fdb53c3b1236"],
    ["oldControlANoRead",5,"2026-12-19T15:14:07+00:00",false,false,1500,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"10e30b786befceda819609868dbd3dcb44fd01b4ffe4c63cc3b731c07f04c85a"],
    ["oldCheckANoRead",5,"2026-12-19T15:14:12+00:00",false,true,1500,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"aa5706a116290010184e7fd7c4e9851bf5a3e1db884bf151ad9ba5db3c8098aa"],
    ["oldControlARead",5,"2026-12-19T15:14:16+00:00",true,false,1500,"unverifiable","unverifiable","stale_element_token","1|initial春天 AF 206","1|initial春天 AF 206","Count 1",0,"639926e0cdd07ade02baa3548f8c72a60d2ae940c33af9ae11b72ecda937a3f3"],
    ["oldControlBRead",5,"2026-12-19T15:14:21+00:00",true,false,1501,"unverifiable","unverifiable","stale_element_token","1|initial春天 AF 206","1|initial春天 AF 206","Count 1",0,"ba6c1de6e3b63cd6ec7104290f3aad175f36fee475a1fdf65ffc8844707e0e94"],
    ["oldCheckBNoRead",5,"2026-12-19T15:14:26+00:00",false,true,1500,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"b1a52e6721961c70e0b88c43b6eba6a5ef7b3108bd579d952dd93dd0f4afbec7"],
    ["oldControlBNoRead",5,"2026-12-19T15:14:31+00:00",false,false,1500,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"26b56fb4ecc00692a8ac5393a685ed6451674daf079aedbe4a8e798f36fea86e"],
    ["oldCheckBRead",5,"2026-12-19T15:14:36+00:00",true,true,1500,"unverifiable","unverifiable","stale_revision","1|initial春天 AF 206","1|initial春天 AF 206","Count 1",0,"12451ef1586aceb72d48d1d0fac3c1b188217592d10fc0228f658ec0e5440b3d"],
    ["oldCheckCNoRead",5,"2026-12-19T15:14:41+00:00",false,true,1501,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"aca8ac60bb98bf90d729115608d17e93756d77d1ef5729471b27aeeb18e4c907"],
    ["oldCheckCRead",5,"2026-12-19T15:14:46+00:00",true,true,1500,"unverifiable","unverifiable","stale_revision","1|initial春天 AF 206","1|initial春天 AF 206","Count 1",0,"009ad811b3bfbc5fc674aca84c13a06e5ac18d42aa65f47aaf568ffd503739f6"],
    ["oldControlCRead",5,"2026-12-19T15:14:51+00:00",true,false,1500,"unverifiable","unverifiable","stale_element_token","1|initial春天 AF 206","1|initial春天 AF 206","Count 1",0,"ef70b8d7f108d4dfc27c3a9bdffa141f48836ec1ee94592b57d26a932b66e911"],
    ["oldControlCNoRead",5,"2026-12-19T15:14:55+00:00",false,false,1501,"unverifiable","unverifiable","unverifiable","1|initial春天 AF 206","2|initial春天 AF 206","Count 2",0,"30cffb1049142da10475edcff81f613e1af4d0fe21507c78e330cf2ab28fe4cc"]
  ]
}
```

</details>
