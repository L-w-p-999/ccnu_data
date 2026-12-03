"""统一公众号来源准入：学校审核与用户明确选源分别表达。"""
def eligible(account):
    if not account.get('enabled') or not account.get('evidence_url'):return False
    if account.get('review_status') in {'撤回','拒绝','不通过','禁用'}:return False
    reviewed=account.get('review_status')=='通过' and bool(account.get('organization_ids'))
    selected=(account.get('source_selection')=='user_selected' and account.get('identity_verified') is True
              and bool(account.get('original_id')) and bool(account.get('identity_evidence')))
    return reviewed or selected
