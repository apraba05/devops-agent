variable "aws_region" {
  type    = string
  default = "${region}"
}

variable "environment" {
  type    = string
  default = "${environment}"
}

variable "project" {
  type    = string
  default = "${project}"
}

variable "bucket_name" {
  type    = string
  default = "${bucket_name}"
}
