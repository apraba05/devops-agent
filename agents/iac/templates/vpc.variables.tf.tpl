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

variable "vpc_cidr" {
  type    = string
  default = "${vpc_cidr}"
}

variable "public_subnet_cidrs" {
  type    = list(string)
  default = ["10.0.1.0/24", "10.0.2.0/24"]
}
