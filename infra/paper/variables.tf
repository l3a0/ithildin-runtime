variable "push_destination_arn" {
  description = "The API destination to paper's push topic, ithildin-paper-push, which the owner creates by hand. The paper apply job passes the paper environment's PAPER_PUSH_DESTINATION_ARN and refuses it empty."
  type        = string
  nullable    = false
  # A value the check refuses is printed in the error, so it is marked sensitive. A value
  # in the wrong account passes here, and IAM refuses its pages at the send.
  sensitive = true

  # Paper's route boundary allows invoking ithildin-paper-push alone, so another destination
  # would leave every page of the check refused at its send, with nothing said at the apply.
  validation {
    condition     = can(regex("^arn:aws:events:us-east-1:[0-9]{12}:api-destination/ithildin-paper-push/[A-Za-z0-9-]+$", var.push_destination_arn))
    error_message = "push_destination_arn is the ARN of paper's own push destination, ithildin-paper-push, in us-east-1."
  }
}
