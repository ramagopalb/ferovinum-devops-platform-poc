/**
 * RDS PostgreSQL Module — Ferovinum DevOps Platform POC
 *
 * Provisions:
 *   - RDS PostgreSQL 15 (Multi-AZ primary instance)
 *   - Read replica for reporting/analytics queries
 *   - Automated backups with 30-day retention
 *   - Performance Insights + Enhanced Monitoring
 *   - Encryption at rest (KMS) + in transit (SSL enforced)
 *   - Parameter group with fintech-grade settings
 *   - CloudWatch alarms: CPU, connections, replication lag, disk
 */

terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.30.0"
    }
    random = {
      source  = "hashicorp/random"
      version = ">= 3.5.0"
    }
  }
}

# ── Variables ──────────────────────────────────────────────────────────────────

variable "identifier" {
  description = "Unique identifier for the RDS instance"
  type        = string
}

variable "vpc_id" {
  description = "VPC ID for the RDS instance"
  type        = string
}

variable "private_subnet_ids" {
  description = "Private subnet IDs for the DB subnet group"
  type        = list(string)
}

variable "allowed_security_group_ids" {
  description = "Security group IDs allowed to connect to RDS"
  type        = list(string)
}

variable "instance_class" {
  description = "RDS instance class"
  type        = string
  default     = "db.t3.medium"
}

variable "allocated_storage" {
  description = "Allocated storage in GiB"
  type        = number
  default     = 100
}

variable "max_allocated_storage" {
  description = "Maximum storage for autoscaling in GiB"
  type        = number
  default     = 500
}

variable "database_name" {
  description = "Name of the initial database"
  type        = string
  default     = "ferovinum"
}

variable "username" {
  description = "Master username for the database"
  type        = string
  default     = "ferovinum_admin"
}

variable "multi_az" {
  description = "Enable Multi-AZ deployment"
  type        = bool
  default     = true
}

variable "create_read_replica" {
  description = "Whether to create a read replica"
  type        = bool
  default     = true
}

variable "backup_retention_period" {
  description = "Number of days to retain automated backups"
  type        = number
  default     = 30
}

variable "environment" {
  description = "Deployment environment"
  type        = string
  default     = "prod"
}

variable "tags" {
  description = "Additional tags for resources"
  type        = map(string)
  default     = {}
}

variable "alarm_cpu_threshold" {
  description = "CPU utilisation % threshold for CloudWatch alarm"
  type        = number
  default     = 80
}

variable "alarm_connections_threshold" {
  description = "Max connections threshold for CloudWatch alarm"
  type        = number
  default     = 400
}

variable "sns_alarm_topic_arn" {
  description = "SNS topic ARN for CloudWatch alarm notifications"
  type        = string
  default     = ""
}

# ── DB Subnet Group ────────────────────────────────────────────────────────────

resource "aws_db_subnet_group" "this" {
  name        = "${var.identifier}-subnet-group"
  description = "DB subnet group for ${var.identifier}"
  subnet_ids  = var.private_subnet_ids

  tags = merge(var.tags, { Name = "${var.identifier}-subnet-group" })
}

# ── Security Group ─────────────────────────────────────────────────────────────

resource "aws_security_group" "rds" {
  name        = "${var.identifier}-rds-sg"
  description = "RDS PostgreSQL security group — ${var.identifier}"
  vpc_id      = var.vpc_id

  dynamic "ingress" {
    for_each = var.allowed_security_group_ids
    content {
      description     = "PostgreSQL from ${ingress.value}"
      from_port       = 5432
      to_port         = 5432
      protocol        = "tcp"
      security_groups = [ingress.value]
    }
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(var.tags, { Name = "${var.identifier}-rds-sg" })
}

# ── KMS Key ────────────────────────────────────────────────────────────────────

resource "aws_kms_key" "rds" {
  description             = "RDS encryption key — ${var.identifier}"
  deletion_window_in_days = 30
  enable_key_rotation     = true

  tags = merge(var.tags, { Name = "${var.identifier}-rds-kms" })
}

resource "aws_kms_alias" "rds" {
  name          = "alias/${var.identifier}-rds"
  target_key_id = aws_kms_key.rds.key_id
}

# ── Parameter Group ────────────────────────────────────────────────────────────

resource "aws_db_parameter_group" "this" {
  name        = "${var.identifier}-pg15"
  family      = "postgres15"
  description = "Custom parameter group for ${var.identifier} — fintech settings"

  # Enforce SSL connections
  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }

  # Enable query logging for audit
  parameter {
    name  = "log_min_duration_statement"
    value = "1000"  # log queries > 1s
  }

  parameter {
    name  = "log_connections"
    value = "1"
  }

  parameter {
    name  = "log_disconnections"
    value = "1"
  }

  # Enable pg_stat_statements for query performance
  parameter {
    name  = "shared_preload_libraries"
    value = "pg_stat_statements,auto_explain"
  }

  parameter {
    name  = "pg_stat_statements.track"
    value = "ALL"
  }

  # Connection pooling settings
  parameter {
    name  = "max_connections"
    value = "500"
  }

  parameter {
    name  = "idle_in_transaction_session_timeout"
    value = "30000"  # 30 seconds
  }

  tags = merge(var.tags, { Name = "${var.identifier}-param-group" })
}

# ── Random Password ────────────────────────────────────────────────────────────

resource "random_password" "master" {
  length           = 32
  special          = true
  override_special = "!#$%^&*"
}

# Store in Secrets Manager
resource "aws_secretsmanager_secret" "rds_master" {
  name                    = "${var.identifier}/rds/master-password"
  description             = "RDS master password for ${var.identifier}"
  kms_key_id              = aws_kms_key.rds.id
  recovery_window_in_days = 30

  tags = var.tags
}

resource "aws_secretsmanager_secret_version" "rds_master" {
  secret_id = aws_secretsmanager_secret.rds_master.id
  secret_string = jsonencode({
    username = var.username
    password = random_password.master.result
    host     = aws_db_instance.primary.address
    port     = 5432
    dbname   = var.database_name
    url      = "postgresql://${var.username}:${random_password.master.result}@${aws_db_instance.primary.address}:5432/${var.database_name}?sslmode=require"
  })
}

# ── RDS Primary Instance ───────────────────────────────────────────────────────

resource "aws_db_instance" "primary" {
  identifier        = var.identifier
  engine            = "postgres"
  engine_version    = "15.5"
  instance_class    = var.instance_class

  allocated_storage     = var.allocated_storage
  max_allocated_storage = var.max_allocated_storage
  storage_type          = "gp3"
  storage_encrypted     = true
  kms_key_id            = aws_kms_key.rds.arn

  db_name  = var.database_name
  username = var.username
  password = random_password.master.result

  multi_az               = var.multi_az
  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [aws_security_group.rds.id]
  parameter_group_name   = aws_db_parameter_group.this.name
  publicly_accessible    = false

  backup_retention_period   = var.backup_retention_period
  backup_window             = "02:00-03:00"
  maintenance_window        = "sun:04:00-sun:05:00"
  copy_tags_to_snapshot     = true
  deletion_protection       = true
  skip_final_snapshot       = false
  final_snapshot_identifier = "${var.identifier}-final-snapshot"

  performance_insights_enabled          = true
  performance_insights_retention_period = 7
  performance_insights_kms_key_id       = aws_kms_key.rds.arn

  monitoring_interval = 60
  monitoring_role_arn = aws_iam_role.enhanced_monitoring.arn

  enabled_cloudwatch_logs_exports = ["postgresql", "upgrade"]

  auto_minor_version_upgrade = true
  apply_immediately          = false

  tags = merge(var.tags, {
    Name        = var.identifier
    Environment = var.environment
  })
}

# ── RDS Read Replica ───────────────────────────────────────────────────────────

resource "aws_db_instance" "replica" {
  count = var.create_read_replica ? 1 : 0

  identifier     = "${var.identifier}-replica"
  instance_class = var.instance_class
  replicate_source_db = aws_db_instance.primary.identifier

  storage_encrypted = true

  performance_insights_enabled          = true
  performance_insights_retention_period = 7

  monitoring_interval = 60
  monitoring_role_arn = aws_iam_role.enhanced_monitoring.arn

  auto_minor_version_upgrade = true
  publicly_accessible        = false
  vpc_security_group_ids     = [aws_security_group.rds.id]

  tags = merge(var.tags, {
    Name        = "${var.identifier}-replica"
    Environment = var.environment
    Role        = "read-replica"
  })
}

# ── Enhanced Monitoring Role ───────────────────────────────────────────────────

resource "aws_iam_role" "enhanced_monitoring" {
  name = "${var.identifier}-rds-monitoring"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "monitoring.rds.amazonaws.com"
        }
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "enhanced_monitoring" {
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"
  role       = aws_iam_role.enhanced_monitoring.name
}

# ── CloudWatch Alarms ──────────────────────────────────────────────────────────

resource "aws_cloudwatch_metric_alarm" "cpu_high" {
  alarm_name          = "${var.identifier}-cpu-high"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  metric_name         = "CPUUtilization"
  namespace           = "AWS/RDS"
  period              = 300
  statistic           = "Average"
  threshold           = var.alarm_cpu_threshold
  alarm_description   = "RDS CPU utilisation above ${var.alarm_cpu_threshold}%"
  alarm_actions       = var.sns_alarm_topic_arn != "" ? [var.sns_alarm_topic_arn] : []

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.primary.id
  }

  tags = var.tags
}

resource "aws_cloudwatch_metric_alarm" "connections_high" {
  alarm_name          = "${var.identifier}-connections-high"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "DatabaseConnections"
  namespace           = "AWS/RDS"
  period              = 60
  statistic           = "Average"
  threshold           = var.alarm_connections_threshold
  alarm_description   = "RDS connection count above ${var.alarm_connections_threshold}"
  alarm_actions       = var.sns_alarm_topic_arn != "" ? [var.sns_alarm_topic_arn] : []

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.primary.id
  }

  tags = var.tags
}

resource "aws_cloudwatch_metric_alarm" "replica_lag" {
  count = var.create_read_replica ? 1 : 0

  alarm_name          = "${var.identifier}-replica-lag"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "ReplicaLag"
  namespace           = "AWS/RDS"
  period              = 60
  statistic           = "Average"
  threshold           = 30  # 30 seconds
  alarm_description   = "RDS replica lag above 30 seconds"
  alarm_actions       = var.sns_alarm_topic_arn != "" ? [var.sns_alarm_topic_arn] : []

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.replica[0].id
  }

  tags = var.tags
}

resource "aws_cloudwatch_metric_alarm" "disk_low" {
  alarm_name          = "${var.identifier}-disk-low"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 1
  metric_name         = "FreeStorageSpace"
  namespace           = "AWS/RDS"
  period              = 300
  statistic           = "Average"
  threshold           = 10737418240  # 10 GiB in bytes
  alarm_description   = "RDS free storage below 10 GiB"
  alarm_actions       = var.sns_alarm_topic_arn != "" ? [var.sns_alarm_topic_arn] : []

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.primary.id
  }

  tags = var.tags
}

# ── Outputs ───────────────────────────────────────────────────────────────────

output "primary_endpoint" {
  description = "Primary RDS instance endpoint"
  value       = aws_db_instance.primary.endpoint
}

output "primary_address" {
  description = "Primary RDS instance address (hostname only)"
  value       = aws_db_instance.primary.address
}

output "replica_endpoint" {
  description = "Read replica endpoint"
  value       = var.create_read_replica ? aws_db_instance.replica[0].endpoint : null
}

output "database_name" {
  description = "Database name"
  value       = var.database_name
}

output "secret_arn" {
  description = "Secrets Manager ARN for the master credentials"
  value       = aws_secretsmanager_secret.rds_master.arn
}

output "security_group_id" {
  description = "RDS security group ID"
  value       = aws_security_group.rds.id
}

output "kms_key_arn" {
  description = "KMS key ARN used for RDS encryption"
  value       = aws_kms_key.rds.arn
}
