                    # Try bare list: strip fences, wrap in dict, re-validate
                    wrapped = '{"proposals": ' + strip_code_fences(content) + '}'
