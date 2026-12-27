# Hướng dẫn workspace CloudStory

## Mục tiêu và canon

- Đây là workspace tự động hóa truyện panel “Ngày Xưa Mây Muốn…”. Mục tiêu không chứng minh tính năng hay tích hợp đã được triển khai; trước khi sửa, kiểm tra code và runtime hiện có.
- Canon tham chiếu: `docs/Cot_truyen.md`, `docs/story_style.md` và `assets/references/may-character-sheet.png`. Đọc nguồn phù hợp trước khi làm nội dung/hình ảnh. Không tự đổi canon, nhận diện Mây, lịch sử đã duyệt hay phong cách; ý tưởng chưa duyệt không phải canon. Mây 8 và 25 tuổi là cùng một người.
- Mặc định 5 cảnh/ảnh riêng; cảnh thứ sáu cần lý do rõ. Giữ lời thoại đúng tuổi, không mặc định câu chuyện phải bi kịch, không sao chép tác phẩm khác.

## Nội dung, TikTok và bảo mật

- Giữ cổng duyệt cho kịch bản, hình và việc đăng production, trừ khi owner phê duyệt rõ policy khác. Nếu chưa đủ điều kiện đăng, ưu tiên draft/export và đăng thủ công.
- Chỉ dùng tích hợp TikTok chính thức sau khi xác minh tài liệu, quyền app/tài khoản, scope và disclosure hiện hành. Không giả lập thao tác giao diện, né xác thực, rate limit hoặc chính sách.
- Không commit/log secrets; dùng cơ chế lưu trữ được duyệt và quyền tối thiểu. Tôn trọng quyền nội dung, ảnh, âm thanh và nhãn AI.
- Chống đăng trùng bằng idempotency/state; request đã gửi không đồng nghĩa đăng thành công. Kết quả không rõ phải được đối soát, không tự gửi lại.
- Gợi ý stack không phải quyết định. Không thêm dependency, dịch vụ hay hạ tầng nếu chưa được duyệt.

## Scope và kiểm tra

- Trước khi sửa, ghi rõ approval, file được phép, thay đổi hành vi và lệnh kiểm tra. Nếu scope hoặc approval chưa rõ, hỏi; không suy diễn từ plan nháp.
- Chỉ sửa đúng allowlist. Với auth, API công khai, dữ liệu, dependency, hạ tầng hay tích hợp ngoài, cần scope/plan rõ và chỉ kiểm tra phần bị ảnh hưởng đã duyệt.
- Chạy kiểm tra hẹp nhất được duyệt; không tự chạy full suite, build rộng, gọi API trả phí hay flow production. Khi lỗi mà cách sửa vượt scope, dừng và báo.
- Không commit, push, amend hoặc sửa file ngoài scope.
- Khi owner thực hiện commit, dùng Conventional Commits: `<type>(scope): mô tả ngắn` (ví dụ: `feat: add CloudStory application foundation`). Agent chỉ đề xuất message, không tự commit/push/amend.

## Báo cáo

Nêu file đã sửa, lệnh và kết quả kiểm tra, rủi ro còn lại, việc chưa làm và mức quick/standard/deep. Phân biệt đề xuất với thứ đã triển khai.
