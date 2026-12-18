
from storage import (
    put_private_object,
    get_private_object,
    private_object_exists,
    delete_private_object,
)

key = "private/proofs/aws-test.txt"
content = b"SortMyEntries AWS S3 integration test"

put_private_object(key, content, "text/plain")
print("1. Upload successful")

assert private_object_exists(key)
print("2. File existence verified")

downloaded = get_private_object(key)
assert downloaded == content
print("3. Download successful")

delete_private_object(key)
assert not private_object_exists(key)
print("4. Permanent deletion successful")
