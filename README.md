<p align="center"><img src="logo.png" width="180" alt="astrbot_plugin_say"></p>

# 指令复述 astrbot_plugin_say

在群里发指令前缀加内容，机器人就把内容原样发出来。不用 @，不经过 LLM，不消耗 token，也不做任何文风改写。

## 前置关系

本插件可独立运行，以下均为软依赖，缺失时自动降级：

| 插件 | 作用 |
| --- | --- |
| astrbot_plugin_core_auth | 提供超级管理员与普通管理员判定 |
| astrbot_plugin_chat_context | 复述内容写入上下文缓存，并登记指令原文不进缓存 |

human_reply 不参与本插件链路，直发会绕过它的发送前处理。

## 安装

1. 将本目录放入 AstrBot 的 data/plugins/ 下。
2. 在管理面板重载插件，配置页会自动生成。
3. 确认总开关 say_enabled 已开启。

## 使用方法

默认前缀为 #说，前缀和内容之间用空格或冒号分隔均可，可在配置页修改或增加前缀。机器人只去掉前缀和分隔符，正文一字不改。

命中指令后消息会被直接接管，不会继续走 LLM。

## 权限说明

- 默认仅超级管理员可用。
- say_awake_qqs 可添加白名单 QQ，白名单优先于角色判定。
- say_allow_admin 打开后普通管理员也可使用。
- 未授权者发指令默认静默忽略，消息交还正常链路；打开 say_reply_on_denied 会回复无权限提示。

## 配置说明

| 配置项 | 含义 |
| --- | --- |
| say_enabled | 总开关 |
| say_prefixes | 指令前缀，多个用逗号分隔 |
| say_awake_qqs | 授权 QQ 白名单 |
| say_allow_admin | 是否放开给普通管理员 |
| say_max_chars | 单次复述字数上限，超出截断，0 为不限 |
| say_group_only | 是否仅群聊生效 |
| say_record_enabled | 是否写本地复述记录 says.jsonl |
| say_into_context_enabled | 是否写入 chat_context 缓存 |
| say_reply_on_denied | 未授权时是否回复提示 |
| say_selftest_enabled | 是否允许自检指令 |
| say_audit_enabled | 是否写审计流水 audit.jsonl |

## 自检

授权者发送指令前缀加自测，即运行解析、截断、权限、联动、存储等检查，逐项输出 PASS/FAIL。自检只做只读检查和临时文件写入，不会改动配置或真的发消息。
