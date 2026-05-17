terraform {
  required_version = ">= 1.5.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

resource "aws_db_subnet_group" "main" {
  name       = "${project}-${environment}-db-subnets"
  subnet_ids = var.subnet_ids

  tags = {
    Environment = var.environment
    Project     = var.project
    ManagedBy   = "DevOps Agent"
  }
}

resource "aws_db_instance" "main" {
  identifier             = "${project}-${environment}-db"
  engine                 = var.engine
  instance_class         = var.instance_class
  allocated_storage      = var.allocated_storage
  db_subnet_group_name   = aws_db_subnet_group.main.name
  username               = var.master_username
  manage_master_user_password = true
  skip_final_snapshot    = var.skip_final_snapshot

  tags = {
    Environment = var.environment
    Project     = var.project
    ManagedBy   = "DevOps Agent"
  }
}
