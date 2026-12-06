# isd_ai_chatbot

| Module | Nội dung |
|---|---|
| [isd_ai_chatbot](isd_ai_chatbot/README.md) | Chatbot: trả lời từ tài liệu và hỏi đáp, lead, CRM, lịch họp, widget nhúng website, REST API |
| `isd_ai_chatbot_openeducat` | Bridge tự cài khi có OpenEduCat + Survey: nút "Invite as User" tạo tài khoản cho lead và điền sẵn khảo sát |

Odoo 18, LGPL-3. Không cần thư viện Python ngoài Odoo.

Zalo OA và Facebook Messenger nay nằm trong **isd_omnichat**. Khi có cả hai module, widget website thành kênh "Website" của Omnichat (chat trực tiếp với nhân viên, giờ chat trực tiếp). Hai module không phụ thuộc nhau: thiếu Omnichat thì widget chạy như cũ.

## Cấu trúc repo (khác isd_omnichat)

Repo **không phải** là module: mỗi module là một thư mục con.

```
isd_ai_chatbot/                  <- repo
├── isd_ai_chatbot/              <- module
└── isd_ai_chatbot_openeducat/   <- module
```

`isd_omnichat` thì ngược lại: gốc repo chính là module.

## Deploy (GitHub Actions, push vào branch của server)

| Server | Clone repo | Thư mục addons | Module |
|---|---|---|---|
| bloompod | `~/addons-system/isd_ai_chatbot` | `~/custom-addons/<module>` | `isd_ai_chatbot` |
| ehub | `/opt/addons-system/isd_ai_chatbot` | `/opt/custom-addons/<module>` | cả hai |
| workplace | `/home/ubuntu/repos/isd_ai_chatbot` | `/home/ubuntu/custom_addons/<module>` | cả hai |

Clone luôn nằm **ngoài** addons path; chỉ thư mục module được rsync sang. Workflow chạy `-u` trước, `update_list` sau.

## Kiểm thử

Addons path phải trỏ vào **thư mục repo** (nơi chứa các module), không phải thư mục cha:

```bash
odoo-bin -c odoo.conf -d <db> --addons-path=<odoo>/addons,<...>/isd_ai_chatbot \
  -i isd_ai_chatbot --test-enable --test-tags=/isd_ai_chatbot --stop-after-init
```
