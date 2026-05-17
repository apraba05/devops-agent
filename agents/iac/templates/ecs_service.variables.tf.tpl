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

variable "cluster_name" {
  type    = string
  default = "${cluster_name}"
}

variable "container_name" {
  type    = string
  default = "${container_name}"
}

variable "container_image" {
  type    = string
  default = "${container_image}"
}

variable "container_port" {
  type    = number
  default = ${container_port}
}

variable "cpu" {
  type    = string
  default = "${cpu}"
}

variable "memory" {
  type    = string
  default = "${memory}"
}

variable "desired_count" {
  type    = number
  default = ${desired_count}
}

variable "subnet_ids" {
  type = list(string)
}

variable "security_group_ids" {
  type = list(string)
}

variable "assign_public_ip" {
  type    = bool
  default = false
}

variable "execution_role_arn" {
  type = string
}

variable "task_role_arn" {
  type = string
}
