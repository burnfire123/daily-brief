output "image" {
  description = "Image name without tag; the server keeps it in ~/daily-brief/image."
  value       = aws_ecr_repository.app.repository_url
}

output "ci_role_arn" {
  value = aws_iam_role.ci.arn
}
