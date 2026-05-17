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

variable "engine" {
  type    = string
  default = "${engine}"
}

variable "instance_class" {
  type    = string
  default = "${instance_class}"
}

variable "allocated_storage" {
  type    = number
  default = ${allocated_storage}
}

variable "subnet_ids" {
  type = list(string)
}

variable "master_username" {
  type    = string
  default = "${master_username}"
}

variable "skip_final_snapshot" {
  type    = bool
  default = true
}
