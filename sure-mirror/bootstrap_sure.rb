# frozen_string_literal: true

# Idempotent Sure bootstrap & post-sync materializer for feishu-shortcut-ledger.
# Invoked via: docker compose exec -T web bin/rails runner - < bootstrap_sure.rb
# Reads SURE_ADMIN_EMAIL / SURE_ADMIN_PASSWORD / SURE_MODE from environment.

require "json"

mode = ENV.fetch("SURE_MODE", "bootstrap")
available_locales = I18n.available_locales.map(&:to_s)
preferred_locale =
  if available_locales.include?("zh-CN")
    "zh-CN"
  elsif available_locales.include?("zh")
    "zh"
  else
    "en"
  end

family = Family.order(:created_at).first
if family.nil?
  family = Family.create!(
    name: "生意生活·一体账本",
    currency: "CNY",
    country: "CN",
    timezone: "Asia/Shanghai",
    date_format: "%Y-%m-%d",
    locale: preferred_locale,
    auto_match_transfers_disabled: true
  )
else
  family.update!(
    name: "生意生活·一体账本",
    currency: "CNY",
    country: "CN",
    timezone: "Asia/Shanghai",
    date_format: "%Y-%m-%d",
    locale: preferred_locale,
    auto_match_transfers_disabled: true
  )
end

email = ENV.fetch("SURE_ADMIN_EMAIL", "ledger@local.sure").strip.downcase
password = ENV.fetch("SURE_ADMIN_PASSWORD")
default_period = Period::PERIODS.key?("last_30_days") ? "last_30_days" : Period::PERIODS.keys.first

user = family.users.find_by(email: email) || family.users.order(:created_at).first
if user.nil?
  user = family.users.create!(
    email: email,
    password: password,
    first_name: "Admin",
    last_name: "",
    role: "admin",
    locale: preferred_locale,
    default_period: default_period,
    onboarded_at: Time.current
  )
else
  attrs = {
    role: "admin",
    locale: preferred_locale,
    onboarded_at: user.onboarded_at || Time.current
  }
  attrs[:password] = password if ENV["SURE_RESET_PASSWORD"] == "1"
  user.update!(attrs)
end
Setting.onboarding_state = "invite_only" if Setting.onboarding_state == "open"

# Ensure active read_write API key for local sync script
api_key = user.api_keys.active.find_by(name: "feishu-ledger-sync")
if api_key.nil?
  api_key = user.api_keys.create!(
    name: "feishu-ledger-sync",
    scopes: ["read_write"],
    source: "web",
    display_key: ApiKey.generate_secure_key
  )
end

opening_date = Date.parse(ENV.fetch("SURE_OPENING_DATE", "2026-04-01"))

ensure_account = lambda do |acc_name, subtype, notes|
  acc = family.accounts.find_by(name: acc_name)
  if acc.nil?
    acc = family.accounts.create!(
      name: acc_name,
      currency: "CNY",
      balance: 0,
      cash_balance: 0,
      status: "active",
      subtype: subtype,
      notes: notes,
      owner: user,
      accountable: Depository.new(subtype: subtype)
    )
  end
  # Remove any current_anchor / reconciliation valuations on manual mirror accounts
  # so ForwardCalculator sums all transactions cleanly from opening_anchor = 0.
  acc.valuations.where.not(kind: "opening_anchor").includes(:entry).find_each do |val|
    val.entry&.destroy!
  end
  Account::OpeningBalanceManager.new(acc).set_opening_balance(balance: 0, date: opening_date)
  acc
end

biz_account = ensure_account.call("生意账本", "checking", "飞书「生意」账本镜像（累计生意净结余）")
life_account = ensure_account.call("生活账本", "cash", "飞书「生活」账本镜像（不含自动联动结余，避免跨账本双计）")

if user.default_account_id.nil?
  user.update!(default_account_id: biz_account.id)
end

# Remove default English starter categories only when no transactions use them yet
desired_names = [
  "项目收入", "服务收入", "生意其他收入", "生活收入",
  "生意成本", "采购原料", "设备工具", "场地房租", "差旅交通", "外包服务", "生意其他",
  "生活开支", "餐饮", "日常", "购物", "居住", "交通", "医疗", "数码", "生活其他"
]
# Repeat until nothing is removable: a parent qualifies only once its unused children are gone (children before parents).
loop do
  removable = family.categories.where.not(name: desired_names).select { |cat| cat.transactions.none? && cat.subcategories.none? }
  break if removable.empty?
  removable.each(&:destroy!)
end

ensure_cat = lambda do |name, color, icon, parent = nil|
  cat = family.categories.find_by(name: name)
  if cat.nil?
    family.categories.create!(
      name: name,
      color: color,
      lucide_icon: icon,
      parent: parent
    )
  else
    cat.update!(
      color: parent ? parent.color : color,
      lucide_icon: icon,
      parent: parent
    )
    cat
  end
end

cats = {}
# Income categories
cats["项目收入"] = ensure_cat.call("项目收入", "#10b981", "briefcase")
cats["服务收入"] = ensure_cat.call("服务收入", "#059669", "sparkles")
cats["生意其他收入"] = ensure_cat.call("生意其他收入", "#34d399", "coins")
cats["生活收入"] = ensure_cat.call("生活收入", "#06b6d4", "wallet")

# Business Expense Root + Subcategories
biz_root = ensure_cat.call("生意成本", "#f59e0b", "briefcase")
cats["生意成本"] = biz_root
cats["采购原料"] = ensure_cat.call("采购原料", "#f59e0b", "package", biz_root)
cats["设备工具"] = ensure_cat.call("设备工具", "#f59e0b", "wrench", biz_root)
cats["场地房租"] = ensure_cat.call("场地房租", "#f59e0b", "building", biz_root)
cats["差旅交通"] = ensure_cat.call("差旅交通", "#f59e0b", "car", biz_root)
cats["外包服务"] = ensure_cat.call("外包服务", "#f59e0b", "users", biz_root)
cats["生意其他"] = ensure_cat.call("生意其他", "#f59e0b", "ellipsis", biz_root)

# Personal Expense Root + Subcategories
life_root = ensure_cat.call("生活开支", "#6366f1", "house")
cats["生活开支"] = life_root
cats["餐饮"] = ensure_cat.call("餐饮", "#6366f1", "utensils", life_root)
cats["日常"] = ensure_cat.call("日常", "#6366f1", "shopping-basket", life_root)
cats["购物"] = ensure_cat.call("购物", "#6366f1", "shopping-bag", life_root)
cats["居住"] = ensure_cat.call("居住", "#6366f1", "home", life_root)
cats["交通"] = ensure_cat.call("交通", "#6366f1", "train", life_root)
cats["医疗"] = ensure_cat.call("医疗", "#6366f1", "heart-pulse", life_root)
cats["数码"] = ensure_cat.call("数码", "#6366f1", "smartphone", life_root)
cats["生活其他"] = ensure_cat.call("生活其他", "#6366f1", "tag", life_root)

# Source tags
tags = {}
{
  "快捷指令" => "#3b82f6",
  "历史迁移" => "#8b5cf6",
  "手工补录" => "#64748b"
}.each do |tname, tcolor|
  tag = family.tags.find_by(name: tname) || family.tags.create!(name: tname, color: tcolor)
  tags[tname] = tag.id
end

if mode == "finalize"
  [biz_account, life_account].each do |acc|
    acc.valuations.where.not(kind: "opening_anchor").includes(:entry).find_each do |val|
      val.entry&.destroy!
    end
    Balance::Materializer.new(acc, strategy: :forward).materialize_balances
    latest = acc.balances.where(currency: acc.currency).order(date: :desc).first
    expected = -acc.entries.where(entryable_type: "Transaction").sum(:amount)
    final_bal = latest ? latest.balance : expected
    acc.update!(balance: final_bal, cash_balance: final_bal)
  end
  family.update!(latest_sync_activity_at: Time.current, latest_sync_completed_at: Time.current)
end

payload = {
  mode: mode,
  locale: preferred_locale,
  available_zh_locales: available_locales.select { |l| l.start_with?("zh") },
  family_id: family.id,
  admin_email: user.email,
  api_key: api_key.plain_key,
  accounts: {
    "生意" => biz_account.id,
    "生活" => life_account.id
  },
  balances: {
    "生意" => biz_account.reload.balance.to_s("F"),
    "生活" => life_account.reload.balance.to_s("F")
  },
  tx_counts: {
    "生意" => biz_account.entries.where(entryable_type: "Transaction").count,
    "生活" => life_account.entries.where(entryable_type: "Transaction").count
  },
  categories: cats.transform_values(&:id),
  tags: tags
}

puts "SURE_BOOTSTRAP_JSON:" + JSON.generate(payload)
