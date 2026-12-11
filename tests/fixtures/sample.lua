local M = {}

local function helper(x)
  return x * 2
end

function M.run(a)
  return helper(a)
end

function M:method(b)
  return b
end

function global_fn()
  return 1
end

return M
