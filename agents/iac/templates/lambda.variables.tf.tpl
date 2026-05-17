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

variable "function_name" {
  type    = string
  default = "${function_name}"
}

variable "handler" {
  type    = string
  default = "${handler}"
}

variable "runtime" {
  type    = string
  default = "${runtime}"
}

variable "deployment_package" {
  type    = string
  default = "${deployment_package}"
}

variable "timeout" {
  type    = number
  default = ${timeout}
}

variable "memory_size" {
  type    = number
  default = ${memory_size}
}

variable "environment_variables" {
  type    = map(string)
  default = {}
}
