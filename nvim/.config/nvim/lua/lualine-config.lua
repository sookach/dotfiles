--- Colors come from palette that colors/cracked.lua publishes, so this file
--- must be required after `colorscheme cracked`
local p = assert(
  vim.g.cracked_palette,
  'lualine-config: run `colorscheme cracked` before requiring this file`'
)
local fg_color = p.bright
local bg_color = p.bg

-- same tier as the theme's monotone icons
local icon_color = p.dim

local rounded_edge = {
  left = "",
  right = "",
}
-- Mode is signalled by brightness: normal rests at mid-grey, insert/replace go
-- pure white, visual and command sit in between.
local mode_color = function()
  local mode_colors = {
    n = p.muted,
    i = p.bright,
    v = p.secondary,
    V = p.secondary,
    ['\22'] = p.secondary,
    R = p.bright,
    c = p.fg,
  }

  return {
    fg = mode_colors[vim.fn.mode()] or p.muted,
    bg = bg_color,
    gui = 'bold',
  }
end


vim.api.nvim_set_hl(0, "LualineTabActive", {
  fg = fg_color,
  bg = bg_color,
})

vim.api.nvim_set_hl(0, "LualineTabInactive", {
  fg = icon_color,
  bg = bg_color,
})

return {
  options = {
    icons_enabled = true,
    globalstatus = true,
    section_separators = {
      left = "",
      right = "",
    },

    component_separators = {
      left = "",
      right = "",
    },
    refresh = {
      statusline = 100,
      tabline = 100,
      winbar = 100,
    },
  },
  sections = {
    lualine_a = {
      {
        function()
          return ''
          --  return ''
        end,
        separator = {
          left = ' ' .. rounded_edge.left,
          right = nil,
        },
        color = mode_color,
      },
      {
        "mode",
        separator = {
          left = rounded_edge.left,
          right = nil,
        },
        color = {
          fg = fg_color,
          bg = bg_color,
          gui = 'bold',
        },
      },
      {
        "tabs",
        mode = 0, -- shows buffer numbers
        tabs_color = {
          active = "LualineTabActive",
          inactive = "LualineTabInactive",
        },
        symbols = {
          modified = "",
          alternate_file = "",
          directory = "",
        },
        icons_enabled = false,
      },
      {
        function()
          return ''
        end,
        color = {
          fg = icon_color,
          bg = bg_color,
          gui = 'bold',
        },
        padding = {
          left = 1,
          right = 0,
        }
      },
      {
        "branch",
        icon = '',
        separator = nil,
        color = {
          fg = fg_color,
          bg = bg_color,
          gui = 'bold',
        },
      },
      {
        function()
          return ''
        end,
        color = {
          fg = icon_color,
          bg = bg_color,
          gui = 'bold',
        },
        separator = nil,
      },
      {
        "filename",
        separator = nil,
        color = {
          fg = fg_color,
          bg = bg_color,
          gui = 'bold',
        },
      },
      {
        'fileformat',
        separator = nil,
        color = {
          fg = icon_color,
          bg = bg_color,
          gui = 'bold',
        },
      },
      {
        'encoding',
        separator = nil,
        color = {
          fg = fg_color,
          bg = bg_color,
          gui = 'bold',
        },
      },
      {
        'filetype',
        separator = nil,
        color = {
          fg = fg_color,
          bg = bg_color,
          gui = 'bold',
        },
      },
      {
        function()
          return ''
        end,
        separator = nil,
        color = {
          fg = icon_color,
          bg = bg_color,
          gui = 'bold',
        },
      },
      {
        "location",
        separator = {
          left = nil,
          right = rounded_edge.right,
        },
        color = {
          fg = fg_color,
          bg = bg_color,
          gui = 'bold',
        },
      },
    },
    lualine_b = {},
    lualine_c = {},
    lualine_x = {},
    lualine_y = {},
    lualine_z = {},
  },
}
