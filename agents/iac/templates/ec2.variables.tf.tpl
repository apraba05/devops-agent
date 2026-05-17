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

variable "instance_type" {
  type    = string
  default = "${instance_type}"
}

variable "subnet_id" {
  type    = string
  default = "${subnet_id}"
}
